"""FastAPI + WebSocket backend for the AIE 3005 live acoustic keystroke cockpit.

Endpoints:
- GET  /                                         -> Single-screen 100vh cockpit HTML
- GET  /wordlists.js                             -> Reused directly from tools/recorder/wordlists.js
- GET  /api/status                               -> Hardware device, active profile, profiles list, replay datasets
- GET  /api/profiles                             -> List all saved profiles
- POST /api/profiles                             -> Create a new profile (warm-start or fresh pretrained SupCon)
- POST /api/profiles/{name}/activate             -> Load & activate a profile
- GET  /api/profiles/{name}/embeddings           -> Live IncrementalTSNE cloud + real training trajectory
- GET  /api/replay/{dataset}/{prompt_id}         -> Full real inference + instrumented beam trace + timing
- GET  /api/replay/{dataset}/{prompt_id}/audio.wav -> Real playable 44.1 kHz WAV of the prompt
- WS   /ws/live                                  -> Pure-audio live streaming (3-layer silence/noise gate + undo)
- WS   /ws/calibrate                             -> Room floor + 5-tap sync + online adaptation + live t-SNE + Full Overfit
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

DEMO_DIR = Path(__file__).resolve().parent
ROOT = DEMO_DIR.parents[1]
if str(DEMO_DIR) not in sys.path:
    sys.path.insert(0, str(DEMO_DIR))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from beam_tracer import BeamResources, StreamingBeamTracer, WordAcousticDecoder, decode_sequence_with_trace  # noqa: E402
from eval.monkeytype_decode import compute_cer_wer  # noqa: E402
from live_tsne import IncrementalTSNE  # noqa: E402
from model_engine import CLASSES_27, AcousticModelEngine, ReplayStore  # noqa: E402
from onset import CalibrationAudioBuffer, LiveOnsetDetector  # noqa: E402


class AppState:
    def __init__(self) -> None:
        self.engine: AcousticModelEngine | None = None
        self.beam_res: BeamResources | None = None
        self.replay: ReplayStore | None = None
        self.adapt_in_progress = False
        self.log_lock = threading.Lock()


state = AppState()


def _append_live_log(profile_name: str | None, entry: dict[str, Any]) -> None:
    """Append structured event to rolling per-profile live_events.jsonl (max ~2,000 lines)."""
    if not profile_name or state.engine is None:
        return
    pdir = state.engine.profiles_dir / profile_name
    pdir.mkdir(parents=True, exist_ok=True)
    log_path = pdir / "live_events.jsonl"
    rec = {"ts": round(time.time(), 3), **entry}
    line = json.dumps(rec, separators=(",", ":")) + "\n"
    with state.log_lock:
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(line)
            if log_path.stat().st_size > 480_000:
                lines = log_path.read_text(encoding="utf-8").splitlines()[-1500:]
                log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    state.beam_res = BeamResources()
    state.replay = ReplayStore()
    state.engine = AcousticModelEngine(prefer_mps=True)
    state.engine.ensure_base_profile("m2_air_base")
    print(
        f"[demo] Ready on device={state.engine.device} | active_profile={state.engine.active_profile} | "
        f"vocab={len(state.beam_res.dict_vocab)} words | replay_datasets={list(state.replay.datasets.keys())}",
        flush=True,
    )
    yield


app = FastAPI(title="AIE 3005 Acoustic Keystroke Cockpit", lifespan=lifespan)


@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static/") or path == "/wordlists.js":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

STATIC_DIR = DEMO_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class CreateProfileReq(BaseModel):
    name: str
    init_mode: str = "m2_air_base"
    clone_from: str = "m2_air_base"


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/wordlists.js")
def serve_wordlists() -> FileResponse:
    wl = ROOT / "tools" / "recorder" / "wordlists.js"
    if not wl.exists():
        raise HTTPException(status_code=404, detail="wordlists.js not found")
    return FileResponse(str(wl), media_type="application/javascript")


@app.get("/api/status")
def api_status() -> dict[str, Any]:
    assert state.engine is not None and state.beam_res is not None and state.replay is not None
    return {
        "device": str(state.engine.device),
        "frontend": state.engine.frontend_name,
        "active_profile": state.engine.active_profile,
        "active_meta": state.engine.active_meta,
        "profiles": state.engine.list_profiles(),
        "replay_datasets": state.replay.list_datasets(),
        "vocab_size": len(state.beam_res.dict_vocab),
        "classes": CLASSES_27,
        "adapt_in_progress": state.adapt_in_progress,
    }


@app.get("/api/profiles")
def api_list_profiles() -> dict[str, Any]:
    assert state.engine is not None
    return {
        "active_profile": state.engine.active_profile,
        "profiles": state.engine.list_profiles(),
    }


@app.post("/api/profiles")
def api_create_profile(req: CreateProfileReq) -> dict[str, Any]:
    assert state.engine is not None
    try:
        with state.engine.infer_lock:
            meta = state.engine.create_profile(req.name, init_mode=req.init_mode, clone_from=req.clone_from)
        return {
            "active_profile": state.engine.active_profile,
            "meta": meta,
            "profiles": state.engine.list_profiles(),
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/profiles/{name}/activate")
def api_activate_profile(name: str) -> dict[str, Any]:
    assert state.engine is not None
    try:
        with state.engine.infer_lock:
            meta = state.engine.load_profile(name)
        return {
            "active_profile": state.engine.active_profile,
            "meta": meta,
        }
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/profiles/{name}/embeddings")
def api_profile_embeddings(name: str) -> dict[str, Any]:
    assert state.engine is not None
    if name == state.engine.active_profile:
        return state.engine.get_embeddings_payload()

    pdir = state.engine.profiles_dir / name
    emb_p = pdir / "embeddings.json"
    tsne_p = pdir / "tsne_state.npz"
    if not emb_p.exists() and not tsne_p.exists():
        raise HTTPException(status_code=404, detail=f"Embeddings for '{name}' not found")

    emb = json.loads(emb_p.read_text(encoding="utf-8")) if emb_p.exists() else {}
    frame = emb.get("frame")
    if tsne_p.exists():
        ts = IncrementalTSNE.load_state(tsne_p)
        frame = ts.export_frame(
            epoch=(frame or {}).get("epoch", 0),
            val_top1=(frame or {}).get("val_top1"),
            val_top3=(frame or {}).get("val_top3"),
            room_val_top1=(frame or {}).get("room_val_top1"),
            room_val_n=(frame or {}).get("room_val_n", 0),
        )
    return {
        "profile_name": name,
        "frame": frame,
        "trajectory": emb.get("trajectory", []),
        "per_key_acc": emb.get("per_key_acc", {}),
    }


@app.get("/api/logs/live")
def api_live_logs(limit: int = 50) -> dict[str, Any]:
    assert state.engine is not None
    prof = state.engine.active_profile
    if not prof:
        return {"profile": None, "events": []}
    log_path = state.engine.profiles_dir / prof / "live_events.jsonl"
    if not log_path.exists():
        return {"profile": prof, "events": []}
    n = max(1, min(int(limit), 500))
    with state.log_lock:
        lines = log_path.read_text(encoding="utf-8").splitlines()[-n:]
    events = []
    for ln in lines:
        try:
            events.append(json.loads(ln))
        except Exception:
            continue
    return {"profile": prof, "events": events}


@app.get("/api/replay/{dataset_id}/{prompt_id}")
def api_replay_prompt(dataset_id: str, prompt_id: int) -> dict[str, Any]:
    assert state.engine is not None and state.beam_res is not None and state.replay is not None
    try:
        p = state.replay.get_prompt(dataset_id, prompt_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    _, rel_times, duration_sec = state.replay.build_prompt_audio(dataset_id, prompt_id)

    with state.engine.infer_lock:
        logits, _, emb_2d = state.engine.predict_batch_windows(p["windows"])
        centroids = dict(state.engine.live_tsne.centroids)
        temp = state.engine.temperature

    trace = decode_sequence_with_trace(logits, state.beam_res, temperature=temp)
    ref = p["typed_text"]

    # Temperature-scaled 27-key posteriors for the full Keyboard Activation Map
    scaled_all = logits / max(temp, 1e-6)
    scaled_all = scaled_all - np.max(scaled_all, axis=1, keepdims=True)
    exp_all = np.exp(scaled_all)
    probs_all = exp_all / np.sum(exp_all, axis=1, keepdims=True)

    enriched_steps = []
    for i, st in enumerate(trace["steps"]):
        xy = [round(float(emb_2d[i, 0]), 4), round(float(emb_2d[i, 1]), 4)]
        probs_27_map = {CLASSES_27[k]: round(float(probs_all[i, k]), 4) for k in range(len(CLASSES_27))}
        nearest = []
        for cand in st["top3_acoustic"]:
            k = cand["label"]
            if k in centroids:
                cx, cy = centroids[k]
                nearest.append({"key": k, "char": cand["char"], "cx": cx, "cy": cy, "prob": cand["prob"]})
        ref_pref = ref[: i + 1]
        raw_m = compute_cer_wer([ref_pref], [st["raw_text"]])
        dict_m = compute_cer_wer([ref_pref], [st["dict_lm"]["best_text"]])
        char_m = compute_cer_wer([ref_pref], [st["char_3gram"]["best_text"]])
        enriched_steps.append({
            **st,
            "time_s": rel_times[i],
            "ref_char": ref[i] if i < len(ref) else "",
            "probs_27": probs_27_map,
            "emb_2d": xy,
            "nearest_centroids": nearest,
            "metrics_raw": {"cer": round(raw_m["cer"], 4), "wer": round(raw_m["wer"], 4)},
            "metrics_dict": {"cer": round(dict_m["cer"], 4), "wer": round(dict_m["wer"], 4)},
            "metrics_char": {"cer": round(char_m["cer"], 4), "wer": round(char_m["wer"], 4)},
        })

    final_raw = compute_cer_wer([ref], [trace["raw_text"]])
    final_dict = compute_cer_wer([ref], [trace["dict_lm_text"]])
    final_char = compute_cer_wer([ref], [trace["char_3gram_text"]])

    return {
        "dataset_id": dataset_id,
        "prompt_id": prompt_id,
        "typed_text": ref,
        "n_chars": p["n_chars"],
        "n_words": p["n_words"],
        "duration_sec": duration_sec,
        "audio_url": f"/api/replay/{dataset_id}/{prompt_id}/audio.wav",
        "profile_name": state.engine.active_profile,
        "raw_text": trace["raw_text"],
        "dict_lm_text": trace["dict_lm_text"],
        "char_3gram_text": trace["char_3gram_text"],
        "dict_lm_final": trace["dict_lm_final"],
        "char_3gram_final": trace["char_3gram_final"],
        "final_metrics": {
            "raw": final_raw,
            "dict_lm": final_dict,
            "char_3gram": final_char,
        },
        "steps": enriched_steps,
    }


@app.get("/api/replay/{dataset_id}/{prompt_id}/audio.wav")
def api_replay_audio(dataset_id: str, prompt_id: int) -> Response:
    assert state.replay is not None
    try:
        wav_bytes, _, _ = state.replay.build_prompt_audio(dataset_id, prompt_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=wav_bytes, media_type="audio/wav", headers={"Cache-Control": "no-store"})


def _attach_step_metrics(steps: list[dict[str, Any]], guided_target: str) -> list[dict[str, Any]]:
    if not guided_target:
        return steps
    out = []
    for st in steps:
        n_typed = len(st["raw_text"])
        ref_sub = guided_target[:n_typed]
        if ref_sub:
            rm = compute_cer_wer([ref_sub], [st["raw_text"]])
            dm = compute_cer_wer([ref_sub], [st["dict_lm"]["best_text"]])
            cm = compute_cer_wer([ref_sub], [st["char_3gram"]["best_text"]])
            out.append({
                **st,
                "metrics_raw": {"cer": round(rm["cer"], 4), "wer": round(rm["wer"], 4)},
                "metrics_dict": {"cer": round(dm["cer"], 4), "wer": round(dm["wer"], 4)},
                "metrics_char": {"cer": round(cm["cer"], 4), "wer": round(cm["wer"], 4)},
            })
        else:
            out.append(st)
    return out


@app.websocket("/ws/live")
async def ws_live(websocket: WebSocket) -> None:
    """Pure-audio word-by-word live decoding WebSocket with continuous DAgger & snap-noise teaching."""
    await websocket.accept()
    assert state.engine is not None and state.beam_res is not None

    detector = LiveOnsetDetector(input_sr=48000, threshold_mult=6.0)
    live_cal_buf = CalibrationAudioBuffer(
        input_sr=48000,
        default_offset_ms=float(state.engine.active_meta.get("sync_offset_ms") or 53.0),
    )
    word_dec = WordAcousticDecoder(state.beam_res, temperature=state.engine.temperature)
    guided_word = ""
    auto_adapt_guided = False
    live_dagger_enabled = False
    live_dagger_since = 0
    live_dagger_last_ts = time.time()
    last_meter_ts = 0.0
    last_space_ts = -1e9
    last_letter_ts = -1e9

    cur_word_windows: list[tuple[np.ndarray, float]] = []
    last_committed_windows: list[tuple[np.ndarray, float]] = []
    last_event_window: tuple[np.ndarray, float] | None = None

    loop = asyncio.get_running_loop()
    out_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def sender_loop() -> None:
        while True:
            item = await out_q.get()
            if item is None:
                break
            await websocket.send_json(item)

    sender_task = asyncio.create_task(sender_loop())

    def push_ws(payload: dict[str, Any]) -> None:
        loop.call_soon_threadsafe(out_q.put_nowait, payload)

    dagger_bg_lock = threading.Lock()
    dagger_bg_busy = {"running": False}

    def run_live_dagger_bg(worker_fn) -> None:
        with dagger_bg_lock:
            if dagger_bg_busy["running"]:
                return
            dagger_bg_busy["running"] = True

        def _target() -> None:
            try:
                worker_fn()
            except Exception as exc:
                push_ws({"type": "live_dagger_notice", "detail": f"DAgger error: {exc}"})
            finally:
                with dagger_bg_lock:
                    dagger_bg_busy["running"] = False

        threading.Thread(target=_target, daemon=True).start()

    def commit_current_word(auto_pause: bool, space_extra: dict[str, Any] | None = None) -> None:
        nonlocal cur_word_windows, last_committed_windows, last_event_window
        win_snap = list(cur_word_windows)
        tgt_snap = guided_word
        c_res = word_dec.commit_word(target_word=guided_word)
        last_committed_windows = win_snap
        cur_word_windows = []
        last_event_window = None
        can_correct = bool(win_snap and state.engine is not None and state.engine.active_profile not in (None, "m2_air_base"))
        payload: dict[str, Any] = {
            "type": "word_committed",
            "auto_pause": auto_pause,
            "can_correct": can_correct,
            **(space_extra or {}),
            **c_res,
        }
        push_ws(payload)

        if (
            auto_adapt_guided
            and state.engine is not None
            and state.engine.active_profile not in (None, "m2_air_base")
            and tgt_snap.isalpha()
            and len(win_snap) == len(tgt_snap)
            and len(win_snap) > 0
        ):
            wins_only = [w for w, _ in win_snap]
            snrs_only = [s for _, s in win_snap]

            def _adapt_word() -> None:
                assert state.engine is not None
                res = state.engine.record_dagger_word_correction(wins_only, tgt_snap, snrs_only)
                push_ws({
                    "type": "word_taught",
                    "auto": True,
                    "target_word": res["target_word"],
                    "n_chars": res["n_chars"],
                    "n_corrected": res["n_corrected"],
                    "meta": dict(state.engine.active_meta),
                })
                push_ws(res["frame"])

            run_live_dagger_bg(_adapt_word)

    push_ws({
        "type": "ready",
        "device": str(state.engine.device),
        "profile": state.engine.active_profile,
        "floor_dbfs": detector.floor_dbfs,
        "floor_rms": detector.floor_rms,
        "threshold_rms": detector.threshold_rms,
        "threshold_mult": detector.threshold_mult,
        "armed": detector.armed,
        "floor_calibrated": detector.floor_calibrated,
        "rejected_count": 0,
        "auto_adapt_guided": auto_adapt_guided,
        "live_dagger": live_dagger_enabled,
    })

    try:
        while True:
            msg = await websocket.receive()
            if msg["type"] == "websocket.disconnect":
                break

            if msg.get("text") is not None:
                data = json.loads(msg["text"])
                kind = data.get("type")
                if kind == "config":
                    if "sample_rate" in data:
                        sr = int(data["sample_rate"])
                        detector.set_input_sr(sr)
                        if bool(data.get("restart_cal")) or sr != live_cal_buf.input_sr:
                            live_cal_buf.calibrated_offset_ms = float(
                                state.engine.active_meta.get("sync_offset_ms") or live_cal_buf.calibrated_offset_ms
                            )
                            live_cal_buf.reset(input_sr=sr, keep_calibration=True)
                    if "threshold_mult" in data:
                        detector.set_threshold_mult(float(data["threshold_mult"]))
                    if "guided_word" in data:
                        guided_word = str(data["guided_word"] or "").strip().lower()
                    elif "guided_target" in data:
                        guided_word = str(data["guided_target"] or "").strip().lower()
                    if "auto_adapt_guided" in data:
                        auto_adapt_guided = bool(data["auto_adapt_guided"])
                    if "live_dagger" in data:
                        live_dagger_enabled = bool(data["live_dagger"]) and state.engine.active_profile not in (None, "m2_air_base")
                        live_cal_buf.set_typing_active(live_dagger_enabled and detector.floor_calibrated)
                    if "armed" in data:
                        detector.set_armed(bool(data["armed"]))
                    push_ws({
                        "type": "config_ack",
                        "sample_rate": detector.input_sr,
                        "threshold_mult": detector.threshold_mult,
                        "floor_dbfs": detector.floor_dbfs,
                        "floor_rms": detector.floor_rms,
                        "threshold_rms": detector.threshold_rms,
                        "armed": detector.armed,
                        "floor_calibrated": detector.floor_calibrated,
                        "auto_adapt_guided": auto_adapt_guided,
                        "live_dagger": live_dagger_enabled,
                    })
                elif kind == "live_keydown":
                    if live_dagger_enabled and state.engine.active_profile not in (None, "m2_air_base"):
                        key_lbl = str(data.get("key_label", ""))
                        if key_lbl in CLASSES_27:
                            live_cal_buf.queue_keydown(key_lbl, int(data["sample_index"]))
                elif kind == "calibrate_floor":
                    detector.start_floor_calibration(float(data.get("duration_sec", 1.5)))
                    push_ws({"type": "floor_cal_started"})
                elif kind == "arm":
                    detector.set_armed(bool(data.get("armed", True)))
                    push_ws({
                        "type": "arm_state",
                        "armed": detector.armed,
                        "floor_calibrated": detector.floor_calibrated,
                    })
                elif kind in ("reset_phrase", "reset_word"):
                    clear_all = kind == "reset_phrase" and bool(data.get("clear_history", True))
                    word_dec.reset(clear_committed=clear_all)
                    cur_word_windows = []
                    last_event_window = None
                    if clear_all:
                        last_committed_windows = []
                    if "guided_word" in data:
                        guided_word = str(data["guided_word"] or "").strip().lower()
                    elif "guided_target" in data:
                        guided_word = str(data["guided_target"] or "").strip().lower()
                    push_ws({"type": "phrase_reset", "clear_history": clear_all})
                elif kind == "undo_last":
                    if cur_word_windows:
                        cur_word_windows.pop()
                        last_event_window = cur_word_windows[-1] if cur_word_windows else None
                    else:
                        last_committed_windows = []
                        last_event_window = None
                    u_res = word_dec.undo_last()
                    push_ws({"type": "phrase_undone", **u_res})
                elif kind in ("commit_word", "finalize_phrase"):
                    if word_dec.cur_logits:
                        commit_current_word(auto_pause=False)
                elif kind == "teach_noise_last":
                    if state.engine.active_profile in (None, "m2_air_base"):
                        push_ws({
                            "type": "live_dagger_notice",
                            "detail": "Select or start a DAgger room profile first to teach finger-snap rejections.",
                        })
                    elif last_event_window is None:
                        push_ws({
                            "type": "live_dagger_notice",
                            "detail": "No recent trigger window available to mark as non-key noise.",
                        })
                    else:
                        win_arr, snr_val = last_event_window
                        last_event_window = None
                        if cur_word_windows:
                            cur_word_windows.pop()
                            u_res = word_dec.undo_last()
                            push_ws({"type": "phrase_undone", **u_res})

                        def _teach_snap() -> None:
                            assert state.engine is not None
                            hn_res = state.engine.record_dagger_hard_noise(win_arr, snr_db=snr_val)
                            frame = state.engine.dagger_update_and_reembed(n_grad_steps=3, tsne_steps=8, save_weights=True)
                            push_ws({
                                "type": "noise_taught",
                                **hn_res,
                                "meta": dict(state.engine.active_meta),
                            })
                            push_ws(frame)

                        run_live_dagger_bg(_teach_snap)
                elif kind == "correct_last_word":
                    tgt = str(data.get("target_word") or "").strip().lower()
                    if state.engine.active_profile in (None, "m2_air_base"):
                        push_ws({
                            "type": "live_dagger_notice",
                            "detail": "Select or start a DAgger room profile first to correct words.",
                        })
                    elif not tgt.isalpha():
                        push_ws({
                            "type": "live_dagger_notice",
                            "detail": "Enter a single English word (letters a–z only).",
                        })
                    elif len(last_committed_windows) != len(tgt) or not last_committed_windows:
                        push_ws({
                            "type": "live_dagger_notice",
                            "detail": f"Need exact length match: last word captured {len(last_committed_windows)} clicks, got '{tgt}' ({len(tgt)}).",
                        })
                    else:
                        wins_only = [w for w, _ in last_committed_windows]
                        snrs_only = [s for _, s in last_committed_windows]

                        def _teach_word() -> None:
                            assert state.engine is not None
                            w_res = state.engine.record_dagger_word_correction(wins_only, tgt, snrs_only)
                            push_ws({
                                "type": "word_taught",
                                "auto": False,
                                "target_word": w_res["target_word"],
                                "n_chars": w_res["n_chars"],
                                "n_corrected": w_res["n_corrected"],
                                "meta": dict(state.engine.active_meta),
                            })
                            push_ws(w_res["frame"])

                        run_live_dagger_bg(_teach_word)
                continue

            raw_bytes = msg.get("bytes")
            if not raw_bytes:
                continue

            chunk = np.frombuffer(raw_bytes, dtype="<f4")
            out = detector.process_chunk(chunk)
            cal_out = live_cal_buf.process_chunk(chunk)

            if out["calibrating"]:
                push_ws({
                    "type": "floor_cal_progress",
                    "progress": round(out["cal_progress"], 3),
                })

            if out["floor_result"] is not None:
                fr = dict(out["floor_result"])
                noise_wins = fr.pop("noise_windows", [])
                if noise_wins:
                    with state.engine.infer_lock:
                        state.engine.add_room_noise_windows(noise_wins)
                        state.engine.set_live_floor_noise(noise_wins)
                live_cal_buf.floor_rms = detector.floor_rms
                live_cal_buf.floor_dbfs = detector.floor_dbfs
                live_cal_buf.set_typing_active(
                    live_dagger_enabled and state.engine.active_profile not in (None, "m2_air_base")
                )
                state.engine.update_profile_calibration_meta(room_floor_dbfs=fr["floor_dbfs"])
                _append_live_log(state.engine.active_profile, {
                    "event": "floor_cal_done",
                    "floor_dbfs": fr["floor_dbfs"],
                    "floor_rms": fr["floor_rms"],
                    "threshold_rms": fr["threshold_rms"],
                    "noise_windows_n": len(noise_wins),
                })
                push_ws({
                    "type": "floor_cal_done",
                    **fr,
                })

            if (
                live_dagger_enabled
                and detector.floor_calibrated
                and state.engine.active_profile not in (None, "m2_air_base")
            ):
                if cal_out["noise_windows"]:
                    with state.engine.infer_lock:
                        state.engine.add_room_noise_windows(cal_out["noise_windows"])
                        state.engine.set_live_floor_noise(cal_out["noise_windows"])

                saw_dg_space = False
                for samp in cal_out["samples"]:
                    d_res = state.engine.record_dagger_sample(
                        key_label=samp["key_label"],
                        win_4410=samp["window"],
                        snr_db=samp["snr_db"],
                    )
                    saw_dg_space = saw_dg_space or (samp["key_label"] == "space")
                    live_dagger_since += 1
                    push_ws({
                        "type": "live_dagger_sample",
                        **d_res,
                        "exact_offset_ms": samp["exact_offset_ms"],
                    })

                saw_dg_snap = False
                for hn in cal_out.get("hard_noise_events", []):
                    hn_res = state.engine.record_dagger_hard_noise(
                        win_4410=hn["window"],
                        snr_db=hn["snr_db"],
                    )
                    saw_dg_snap = True
                    live_dagger_since += 1
                    push_ws({"type": "hard_noise_saved", **hn_res})

                now_dg = time.time()
                if live_dagger_since > 0 and (
                    saw_dg_space
                    or saw_dg_snap
                    or live_dagger_since >= 4
                    or (now_dg - live_dagger_last_ts) >= 2.5
                ):
                    live_dagger_since = 0
                    live_dagger_last_ts = now_dg
                    should_save_live = (len(state.engine._room_y) + len(state.engine._room_hard_noise_X)) % 10 == 0

                    def _bg_live_fit() -> None:
                        assert state.engine is not None
                        frame = state.engine.dagger_update_and_reembed(
                            n_grad_steps=3, tsne_steps=12, save_weights=should_save_live
                        )
                        push_ws(frame)

                    run_live_dagger_bg(_bg_live_fit)

            for rej_reason in out["rejected_reasons"]:
                _append_live_log(state.engine.active_profile, {
                    "event": "rejected_physical",
                    "reason": rej_reason,
                    **detector.last_reject_detail,
                })

            now_s = time.monotonic()
            # Auto-commit word after 1.15 s pause so deliberate words aren't prematurely split
            if not out["events"] and len(word_dec.cur_logits) > 0 and (now_s - last_letter_ts) >= 1.15:
                last_letter_ts = now_s
                commit_current_word(auto_pause=True)

            if out["rejected_reasons"] or (now_s - last_meter_ts >= 0.065):
                last_meter_ts = now_s
                push_ws({
                    "type": "meter",
                    "level_rms": out["level_rms"],
                    "floor_rms": out["floor_rms"],
                    "threshold_rms": out["threshold_rms"],
                    "rejected_count": out["rejected_count"],
                    "last_reject": out["rejected_reasons"][-1] if out["rejected_reasons"] else None,
                    "armed": out["armed"],
                })

            for ev in out["events"]:
                with state.engine.infer_lock:
                    pred = state.engine.predict_window(ev["window"], snr_db=ev["snr_db"])

                if pred["is_noise"]:
                    detector.rejected_count += 1
                    _append_live_log(state.engine.active_profile, {
                        "event": "rejected_noise",
                        "noise_prob": pred["noise_prob"],
                        "floor_sim": pred["floor_sim"],
                        "peak_abs": ev["peak_abs"],
                        "hp_burst_pk": ev["hp_burst_pk"],
                        "snr_db": ev["snr_db"],
                        "top1": pred["top3"][0] if pred["top3"] else None,
                    })
                    push_ws({
                        "type": "noise_rejected",
                        "reason": "neural_noise",
                        "noise_prob": pred["noise_prob"],
                        "floor_sim": pred["floor_sim"],
                        "rejected_count": detector.rejected_count,
                    })
                    continue

                now_ev = time.monotonic()
                top1_key = pred["top3"][0]["key"] if pred["top3"] else ""
                is_space = bool(top1_key == "space" and pred["probs_27"].get("space", 0.0) >= 0.42)
                max_letter_p = max(pred["probs_27"][k] for k in CLASSES_27[:26])

                # Reject ambiguous low-SNR space-like glitches before polluting the current word
                if top1_key == "space" and not is_space and max_letter_p < 0.24 and ev["snr_db"] < 14.0:
                    detector.rejected_count += 1
                    _append_live_log(state.engine.active_profile, {
                        "event": "rejected_noise",
                        "reason": "low_conf_noise",
                        "noise_prob": pred["noise_prob"],
                        "max_letter_p": round(float(max_letter_p), 4),
                        "snr_db": ev["snr_db"],
                    })
                    push_ws({
                        "type": "noise_rejected",
                        "reason": "low_conf_noise",
                        "rejected_count": detector.rejected_count,
                    })
                    continue

                if is_space:
                    if (now_ev - last_space_ts) < 0.16 and ev["snr_db"] < 14.0:
                        push_ws({"type": "space_ignored", "reason": "space_rebound"})
                        continue
                    last_space_ts = now_ev
                    if len(word_dec.cur_logits) == 0:
                        push_ws({"type": "space_ignored", "reason": "empty_word"})
                        continue
                    _append_live_log(state.engine.active_profile, {
                        "event": "accepted_space",
                        "snr_db": ev["snr_db"],
                        "infer_ms": pred["infer_ms"],
                        "committed_word": word_dec.decode_current().get("best_word", ""),
                    })
                    commit_current_word(
                        auto_pause=False,
                        space_extra={
                            "snr_db": ev["snr_db"],
                            "infer_ms": pred["infer_ms"],
                            "probs_27": pred["probs_27"],
                            "top3_acoustic": pred["top3"],
                            "emb_2d": pred["emb_2d"],
                            "nearest_centroids": pred["nearest_centroids"],
                        },
                    )
                    continue

                last_letter_ts = now_ev
                win_copy = ev["window"].copy()
                cur_word_windows.append((win_copy, float(ev["snr_db"])))
                last_event_window = cur_word_windows[-1]
                w_out = word_dec.push_keystroke(pred["logits"], step_meta={"snr_db": ev["snr_db"], "infer_ms": pred["infer_ms"]})
                _append_live_log(state.engine.active_profile, {
                    "event": "accepted",
                    "t": w_out["t"],
                    "peak_abs": ev["peak_abs"],
                    "hp_burst_pk": ev["hp_burst_pk"],
                    "snr_db": ev["snr_db"],
                    "rise_ratio": ev["rise_ratio"],
                    "decay_ratio": ev["decay_ratio"],
                    "noise_prob": pred["noise_prob"],
                    "floor_sim": pred["floor_sim"],
                    "infer_ms": pred["infer_ms"],
                    "top3": pred["top3"],
                    "raw_word": w_out["raw_word"],
                    "best_word": w_out["best_word"],
                })
                push_ws({
                    "type": "keystroke",
                    "t": w_out["t"],
                    "n_clicks": w_out["n_clicks"],
                    "peak_time_s": ev["peak_time_s"],
                    "snr_db": ev["snr_db"],
                    "rms_dbfs": ev["rms_dbfs"],
                    "rise_ratio": ev["rise_ratio"],
                    "decay_ratio": ev["decay_ratio"],
                    "noise_prob": pred["noise_prob"],
                    "floor_sim": pred["floor_sim"],
                    "infer_ms": pred["infer_ms"],
                    "probs_27": pred["probs_27"],
                    "top3_acoustic": w_out["top3_acoustic"],
                    "raw_char": w_out["raw_char"],
                    "raw_word": w_out["raw_word"],
                    "best_word": w_out["best_word"],
                    "top3_words": w_out["top3_words"],
                    "emb_2d": pred["emb_2d"],
                    "nearest_centroids": pred["nearest_centroids"],
                })
    except WebSocketDisconnect:
        return
    finally:
        try:
            out_q.put_nowait(None)
            await sender_task
        except Exception:
            sender_task.cancel()
        if state.engine is not None and live_dagger_enabled:
            with state.engine.infer_lock:
                if state.engine.active_profile not in (None, "m2_air_base") and state.engine._dagger_step_count > 0:
                    state.engine.save_active_weights()
                else:
                    state.engine.flush_room_samples()


@app.websocket("/ws/calibrate")
async def ws_calibrate(websocket: WebSocket) -> None:
    """DAgger live calibration WebSocket: predict-first, upweight mistakes, update stage4+head+t-SNE."""
    await websocket.accept()
    assert state.engine is not None

    cal_buf = CalibrationAudioBuffer(
        input_sr=48000,
        default_offset_ms=float(state.engine.active_meta.get("sync_offset_ms") or 53.0),
    )

    loop = asyncio.get_running_loop()
    out_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def sender_loop() -> None:
        while True:
            item = await out_q.get()
            if item is None:
                break
            await websocket.send_json(item)

    sender_task = asyncio.create_task(sender_loop())

    def push_ws(payload: dict[str, Any]) -> None:
        loop.call_soon_threadsafe(out_q.put_nowait, payload)

    online_state = {
        "running": False,
        "samples_since_tsne": 0,
        "last_tsne_ts": time.time(),
    }

    def maybe_launch_dagger_update(force: bool = False) -> None:
        if online_state["running"] or state.adapt_in_progress or state.engine is None:
            return
        if state.engine.active_profile in (None, "m2_air_base"):
            return
        since = online_state["samples_since_tsne"]
        elapsed = time.time() - online_state["last_tsne_ts"]
        if force and since > 0:
            pass
        elif since >= 4 or (since >= 1 and elapsed >= 2.0):
            pass
        else:
            return

        online_state["running"] = True
        online_state["samples_since_tsne"] = 0
        online_state["last_tsne_ts"] = time.time()
        should_save = (len(state.engine._room_y) + len(state.engine._room_hard_noise_X)) % 10 == 0

        def run_dagger() -> None:
            try:
                assert state.engine is not None
                frame = state.engine.dagger_update_and_reembed(n_grad_steps=3, tsne_steps=15, save_weights=should_save)
                push_ws(frame)
            except Exception as exc:
                push_ws({"type": "online_error", "detail": str(exc)})
            finally:
                online_state["running"] = False

        threading.Thread(target=run_dagger, daemon=True).start()

    push_ws({
        "type": "cal_ready",
        "profile": state.engine.active_profile,
        "counts": state.engine.get_room_counts(),
        "total_room_samples": len(state.engine._room_y),
        "sync_offset_ms": cal_buf.calibrated_offset_ms,
        "room_floor_dbfs": state.engine.active_meta.get("room_floor_dbfs"),
        "per_key_acc": state.engine.active_meta.get("per_key_acc", {}),
    })

    try:
        while True:
            msg = await websocket.receive()
            if msg["type"] == "websocket.disconnect":
                break

            if msg.get("text") is not None:
                data = json.loads(msg["text"])
                kind = data.get("type")

                if kind == "start_session":
                    sr = int(data.get("sample_rate", 48000))
                    keep_cal = bool(data.get("keep_calibration", False))
                    cal_buf.reset(input_sr=sr, keep_calibration=keep_cal)
                    if keep_cal:
                        cal_buf.set_typing_active(True)
                    push_ws({
                        "type": "session_started",
                        "sample_rate": sr,
                        "sync_offset_ms": cal_buf.calibrated_offset_ms,
                    })
                elif kind == "start_floor":
                    cal_buf.start_room_floor(float(data.get("duration_sec", 2.0)))
                    push_ws({"type": "floor_started"})
                elif kind == "sync_tap":
                    cal_buf.queue_sync_tap(int(data["sample_index"]))
                elif kind == "keydown":
                    if state.engine.active_profile == "m2_air_base":
                        continue
                    key_lbl = str(data.get("key_label", ""))
                    if key_lbl in CLASSES_27:
                        cal_buf.queue_keydown(key_lbl, int(data["sample_index"]))
                elif kind == "save_dagger":
                    if state.engine.active_profile in (None, "m2_air_base"):
                        push_ws({"type": "adapt_error", "detail": "m2_air_base is read-only. Create a room profile first."})
                        continue
                    with state.engine.infer_lock:
                        if state.engine._dagger_step_count > 0 or len(state.engine._room_y) > 0:
                            if online_state["samples_since_tsne"] > 0:
                                online_state["samples_since_tsne"] = 0
                                _ = state.engine.dagger_update_and_reembed(n_grad_steps=3, tsne_steps=12, save_weights=False)
                        meta = state.engine.save_active_weights()
                    push_ws({"type": "dagger_saved", "meta": meta})
                elif kind in ("adapt_lora", "overfit_room"):
                    if state.engine.active_profile == "m2_air_base":
                        push_ws({
                            "type": "adapt_error",
                            "detail": "m2_air_base is read-only. Click '+ New' to create a room profile first.",
                        })
                        continue
                    if state.adapt_in_progress:
                        push_ws({"type": "adapt_error", "detail": "Overfit adaptation already running."})
                        continue
                    mix_mode = str(data.get("mix_mode", "auto"))
                    epochs = int(data.get("epochs", 12))
                    state.adapt_in_progress = True

                    def on_progress(evt: dict[str, Any]) -> None:
                        push_ws(evt)

                    def run_overfit() -> None:
                        try:
                            assert state.engine is not None
                            with state.engine.infer_lock:
                                meta = state.engine.overfit_active_profile(
                                    mix_mode=mix_mode,
                                    epochs=epochs,
                                    progress_cb=on_progress,
                                )
                            push_ws({"type": "adapt_done", "meta": meta})
                        except Exception as exc:
                            push_ws({"type": "adapt_error", "detail": str(exc)})
                        finally:
                            state.adapt_in_progress = False

                    threading.Thread(target=run_overfit, daemon=True).start()
                continue

            raw_bytes = msg.get("bytes")
            if not raw_bytes:
                continue

            chunk = np.frombuffer(raw_bytes, dtype="<f4")
            out = cal_buf.process_chunk(chunk)

            if out["cal_floor_active"]:
                push_ws({
                    "type": "floor_progress",
                    "progress": round(out["cal_floor_progress"], 3),
                })

            if out["floor_done"] is not None:
                state.engine.update_profile_calibration_meta(room_floor_dbfs=out["floor_done"]["floor_dbfs"])
                push_ws({"type": "floor_done", **out["floor_done"]})

            if out["noise_windows"]:
                with state.engine.infer_lock:
                    state.engine.add_room_noise_windows(out["noise_windows"])
                    state.engine.set_live_floor_noise(out["noise_windows"])

            for sr_ev in out["sync_results"]:
                state.engine.update_profile_calibration_meta(sync_offset_ms=sr_ev["median_offset_ms"])
                if sr_ev.get("tap_index", 0) >= 5:
                    cal_buf.set_typing_active(True)
                push_ws({"type": "sync_tap_measured", **sr_ev})

            saw_space = False
            for samp in out["samples"]:
                d_res = state.engine.record_dagger_sample(
                    key_label=samp["key_label"],
                    win_4410=samp["window"],
                    snr_db=samp["snr_db"],
                )
                saw_space = saw_space or (samp["key_label"] == "space")
                online_state["samples_since_tsne"] += 1
                push_ws({
                    "type": "sample_saved",
                    **d_res,
                    "exact_offset_ms": samp["exact_offset_ms"],
                })

            saw_hard_noise = False
            for hn in out.get("hard_noise_events", []):
                if state.engine.active_profile in (None, "m2_air_base"):
                    continue
                hn_res = state.engine.record_dagger_hard_noise(
                    win_4410=hn["window"],
                    snr_db=hn["snr_db"],
                )
                saw_hard_noise = True
                online_state["samples_since_tsne"] += 1
                push_ws({"type": "hard_noise_saved", **hn_res})

            maybe_launch_dagger_update(force=(saw_space or saw_hard_noise))
    except WebSocketDisconnect:
        pass
    finally:
        try:
            out_q.put_nowait(None)
            await sender_task
        except Exception:
            sender_task.cancel()
        if state.engine is not None:
            with state.engine.infer_lock:
                if state.engine.active_profile not in (None, "m2_air_base") and state.engine._dagger_step_count > 0:
                    state.engine.save_active_weights()
                else:
                    state.engine.flush_room_samples()
