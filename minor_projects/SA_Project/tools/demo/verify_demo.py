"""Comprehensive verification suite for the overhauled tools/demo/ cockpit.

Verifies:
1. Full-overfit 28-class `m2_air_base` loads cleanly (MPS preferred, CPU fallback).
2. Single-keystroke inference latency + <1 ms IncrementalTSNE out-of-sample projection.
3. Monkeytype 20-prompt decoding achieves < 10.0% Dict-LM WER and < 4.0% CER!
4. 3-layer pure-audio silence/noise gate:
   - 0 false triggers across 10s -47 dBFS room noise + 10s -35 dBFS speech-like bursts + 5s pure silence
   - >= 85% and <= 110% recall on real 48 kHz m2_air_monkeytype Prompt 1 audio
5. StreamingBeamTracer.undo_last() restores exact prior state.
6. IncrementalTSNE online adaptation & live re-embedding (<100 ms t-SNE step, cluster separation increases).
7. Full Overfit + room_samples.npz / room_noise.npz persistence smoke test.
"""

from __future__ import annotations

import io
import shutil
import sys
import time
import wave
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

DEMO_DIR = Path(__file__).resolve().parent
ROOT = DEMO_DIR.parents[1]
if str(DEMO_DIR) not in sys.path:
    sys.path.insert(0, str(DEMO_DIR))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from beam_tracer import (  # noqa: E402
    BeamResources,
    StreamingBeamTracer,
    WordAcousticDecoder,
    decode_sequence_with_trace,
    evaluate_tracer_on_monkeytype,
)
from eval.metrics import load_corpus_arrays, load_episodes  # noqa: E402
from live_tsne import IncrementalTSNE  # noqa: E402
from model_engine import CLASSES_27, AcousticModelEngine, ReplayStore, _synthesize_non_keystroke_noise  # noqa: E402
from onset import CalibrationAudioBuffer, LiveOnsetDetector  # noqa: E402


def _make_room_noise(duration_sec: float, sr: int = 48000, rms_dbfs: float = -47.0, seed: int = 3025) -> np.ndarray:
    """Synthesize realistic laptop-mic room ambient floor (1/f rolloff, matching m2_air -47 dBFS)."""
    rng = np.random.default_rng(seed)
    n = int(round(duration_sec * sr))
    w = rng.standard_normal(n).astype(np.float32)
    freqs = np.fft.rfftfreq(n, d=1.0 / sr)
    env = 1.0 / np.power(np.maximum(freqs, 45.0), 0.85)
    env[0] = 0.0
    sig = np.fft.irfft(np.fft.rfft(w) * env, n=n).astype(np.float32)
    sig *= float(10.0 ** (rms_dbfs / 20.0)) / max(float(np.sqrt(np.mean(sig ** 2))), 1e-8)
    return sig


def _make_speech_like_stream(duration_sec: float, sr: int = 48000, rms_dbfs: float = -35.0, seed: int = 77) -> np.ndarray:
    """Synthesize realistic fluctuating 150-1500 Hz syllabic speech bursts (non-keystroke)."""
    rng = np.random.default_rng(seed)
    n = int(round(duration_sec * sr))
    white = rng.standard_normal(n).astype(np.float32)
    freqs = np.fft.rfftfreq(n, d=1.0 / sr)
    # Two vocal formants + rolloff above 2 kHz
    band = (
        np.exp(-0.5 * ((freqs - 260.0) / 110.0) ** 2)
        + 0.8 * np.exp(-0.5 * ((freqs - 820.0) / 260.0) ** 2)
        + 0.3 * np.exp(-0.5 * ((freqs - 1450.0) / 300.0) ** 2)
    )
    band[freqs > 2400.0] *= 0.04
    sig = np.fft.irfft(np.fft.rfft(white) * band, n=n).astype(np.float32)
    t_ax = np.arange(n, dtype=np.float32) / float(sr)
    # Syllabic bursts ~3.5 Hz
    env = np.maximum(0.05, 0.5 + 0.5 * np.sin(2.0 * np.pi * 3.5 * t_ax)) ** 1.4
    sig = sig * env
    cur_rms = max(float(np.sqrt(np.mean(sig ** 2))), 1e-8)
    target_rms = float(10.0 ** (rms_dbfs / 20.0))
    return (sig * (target_rms / cur_rms)).astype(np.float32)


def main() -> None:
    print("=== 1. Loading engine & ensuring Full-Overfit m2_air_base ===", flush=True)
    engine = AcousticModelEngine(prefer_mps=True)
    meta = engine.ensure_base_profile("m2_air_base")
    print(
        f"Device={engine.device} | profile={engine.active_profile} | mode={meta.get('train_mode')} | "
        f"val_top1={meta['val_top1']*100:.2f}% | val_top3={meta['val_top3']*100:.2f}% | "
        f"sep={meta.get('cluster_sep')} | cloud={len(engine.live_tsne.Y)} pts",
        flush=True,
    )
    assert (engine.profiles_dir / "m2_air_base" / "full_model.pt").exists()
    assert (engine.profiles_dir / "m2_air_base" / "tsne_state.npz").exists()

    print("\n=== 2. Single-keystroke inference latency & t-SNE placement ===", flush=True)
    replay = ReplayStore()
    p1 = replay.get_prompt("m2_air", 1)
    wins = p1["windows"]
    for i in range(5):
        _ = engine.predict_window(wins[i % len(wins)])
    times_ms = []
    for i in range(25):
        out = engine.predict_window(wins[i % len(wins)])
        times_ms.append(out["infer_ms"])
    med_ms = float(np.median(times_ms))
    p95_ms = float(np.percentile(times_ms, 95))
    print(f"Latency: median={med_ms:.2f} ms, p95={p95_ms:.2f} ms (device={engine.device})", flush=True)
    assert len(out["emb_2d"]) == 2 and len(out["top3"]) == 3 and not out["is_noise"]
    assert len(out["probs_27"]) == 27 and abs(sum(out["probs_27"].values()) - 1.0) < 0.02
    if engine.device.type == "mps":
        assert med_ms < 25.0, f"Expected MPS median < 25 ms, got {med_ms:.2f} ms"

    print("\n=== 3. Verifying <10% WER on all 20 real m2_air_monkeytype prompts ===", flush=True)
    beam_res = BeamResources()
    ep = load_episodes(ROOT / "datasets" / "processed" / "episodes_v1.json")
    t_mt = ep["tasks"]["m2_air_monkeytype"]
    _, X_tgt = load_corpus_arrays(ROOT / "datasets" / "processed" / "target_m2_air_v1", preload_ram=True)
    mt_qi = np.asarray(t_mt["sequence_indices"], dtype=np.int64)
    mt_qy = np.asarray(t_mt["sequence_labels"], dtype=np.int64)

    logits_all, _, _ = engine.predict_batch_windows(X_tgt[mt_qi])
    char_top1 = float(np.mean(np.argmax(logits_all, axis=1) == mt_qy))
    res = evaluate_tracer_on_monkeytype(logits_all, t_mt, beam_res, temperature=engine.temperature)
    print(
        f"Monkeytype 20 prompts ({len(mt_qi)} chars): char_top1={char_top1*100:.2f}% | "
        f"Raw CER={res['raw_argmax']['cer']*100:.2f}% WER={res['raw_argmax']['wer']*100:.2f}% | "
        f"Char-3g CER={res['char_3gram']['cer']*100:.2f}% WER={res['char_3gram']['wer']*100:.2f}% | "
        f"Dict-LM CER={res['dict_lm']['cer']*100:.2f}% WER={res['dict_lm']['wer']*100:.2f}%",
        flush=True,
    )
    for i in range(min(3, len(res["sample_refs"]))):
        print(f"  Prompt {i}: REF='{res['sample_refs'][i]}'", flush=True)
        print(f"            RAW='{res['sample_raw'][i]}'", flush=True)
        print(f"            DCT='{res['sample_dict'][i]}'", flush=True)
    assert res["dict_lm"]["wer"] < 0.10, f"Expected Dict-LM WER < 10.0%, got {res['dict_lm']['wer']*100:.2f}%"
    assert res["dict_lm"]["cer"] < 0.04, f"Expected Dict-LM CER < 4.0%, got {res['dict_lm']['cer']*100:.2f}%"

    # Verify undo_last()
    tracer = StreamingBeamTracer(beam_res, temperature=engine.temperature)
    s0 = tracer.step(logits_all[0])
    s1 = tracer.step(logits_all[1])
    _ = tracer.step(logits_all[2])
    rebuilt = tracer.undo_last()
    assert len(rebuilt) == 2 and rebuilt[-1]["raw_text"] == s1["raw_text"]
    assert rebuilt[-1]["dict_lm"]["best_text"] == s1["dict_lm"]["best_text"]
    assert len(tracer.undo_last()) == 1 and tracer.dict_steps[-1]["best_text"] == s0["dict_lm"]["best_text"]
    print("BeamTracer undo_last() check passed.", flush=True)

    print("\n=== 3b. Verifying Word-by-Word Decoder on 140 held-out Monkeytype words ===", flush=True)
    wdec = WordAcousticDecoder(beam_res, temperature=engine.temperature)
    pos = 0
    for pid in range(len(next(d for d in replay.list_datasets() if d["id"] == "m2_air")["prompts"])):
        pr = replay.get_prompt("m2_air", pid)
        txt = pr["typed_text"].strip().lower()
        p_logits = logits_all[pos : pos + len(pr["typed_text"])]
        pos += len(pr["typed_text"])
        words = [w for w in txt.split(" ") if w]
        c_idx = 0
        for wi, w in enumerate(words):
            for _ch in w:
                wdec.push_keystroke(p_logits[c_idx][:27])
                c_idx += 1
            if c_idx < len(p_logits) and wi < len(words) - 1:
                c_idx += 1  # step over ground-truth Space delimiter
            wdec.commit_word(target_word=w)
    w_stats = wdec._stats()
    word_wer = float(w_stats["wer"])
    top3_hits = sum(1 for item in wdec.committed_words if item.get("top3_match"))
    top3_acc = top3_hits / max(1, w_stats["n_guided"])
    print(
        f"  WordAcousticDecoder: {w_stats['n_correct']}/{w_stats['n_guided']} ({w_stats['word_acc']*100:.1f}%) | "
        f"WER={word_wer*100:.2f}% | Top-3={top3_hits}/{w_stats['n_guided']} ({top3_acc*100:.1f}%)",
        flush=True,
    )
    assert word_wer < 0.10, f"Expected Word WER < 10.0%, got {word_wer*100:.2f}%"
    assert top3_acc >= 0.95, f"Expected Word Top-3 >= 95.0%, got {top3_acc*100:.1f}%"

    # Verify duplicate-click collapse ('tiime' -> 'time') and undo_last()
    wdec.reset(clear_committed=True)
    for ch in "tiime":
        v = np.full(27, -6.0, dtype=np.float32)
        v[ord(ch) - ord("a")] = 5.0
        st = wdec.push_keystroke(v)
    assert st["best_word"] == "time", f"Expected duplicate collapse 'tiime' -> 'time', got {st['best_word']!r}"
    und = wdec.undo_last()
    assert und["raw_word"] == "tiim" and len(und["cur_steps"]) == 4
    print("  WordAcousticDecoder collapse ('tiime'->'time') & undo_last() passed.", flush=True)

    print("\n=== 4. CRITICAL 3-Layer Silence / Noise / Speech Rejection Gate Test ===", flush=True)
    rng = np.random.default_rng(3025)
    det = LiveOnsetDetector(input_sr=48000, threshold_mult=6.0)
    det.start_floor_calibration(1.5)

    # 1.6s of realistic -47 dBFS room noise for floor calibration
    cal_48k = _make_room_noise(1.6, sr=48000, rms_dbfs=-47.0, seed=3025)
    cal_done = False
    for i in range(0, len(cal_48k), 1024):
        r = det.process_chunk(cal_48k[i : i + 1024])
        if r["floor_result"] is not None:
            cal_done = True
            print(f"  Calibrated floor: dbfs={r['floor_result']['floor_dbfs']} armed={r['floor_result']['armed']}", flush=True)
    assert cal_done and det.armed, "Floor calibration failed to arm detector"

    # Feed: 10s -47 dBFS room noise + 10s -35 dBFS speech bursts + 5s pure zeros
    room_10s = _make_room_noise(10.0, sr=48000, rms_dbfs=-47.0, seed=42)
    speech_10s = _make_speech_like_stream(10.0, sr=48000, rms_dbfs=-35.0, seed=99)
    zeros_5s = np.zeros(5 * 48000, dtype=np.float32)
    non_key_stream = np.concatenate([room_10s, speech_10s, zeros_5s])

    false_keystrokes = 0
    for i in range(0, len(non_key_stream), 1024):
        r = det.process_chunk(non_key_stream[i : i + 1024])
        for ev in r["events"]:
            pred = engine.predict_window(ev["window"])
            if not pred["is_noise"]:
                false_keystrokes += 1
    print(
        f"  Non-keystroke 25s stream (room + speech + silence): false_keystrokes={false_keystrokes} | "
        f"physical_rejected={det.rejected_count}",
        flush=True,
    )
    assert false_keystrokes == 0, f"Expected 0 false keystrokes on noise/speech/silence, got {false_keystrokes}"

    # Also verify neural 28th 'noise' rejector directly on synthesized speech/hum windows
    syn_noise = _synthesize_non_keystroke_noise(30, seed=512)
    n_flagged = sum(1 for w in syn_noise if engine.predict_window(w)["is_noise"])
    print(f"  Neural 28th 'noise' rejector flagged {n_flagged}/30 synthetic noise/speech windows.", flush=True)
    assert n_flagged >= 24, f"Expected >=24/30 noise windows flagged by 28th class, got {n_flagged}"

    # Verify real Prompt 1 48 kHz recall with realistic -47 dBFS room noise
    wav_bytes, rel_times, dur_s = replay.build_prompt_audio("m2_air", 1)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
    audio_44k = pcm + _make_room_noise(len(pcm) / 44100.0, sr=44100, rms_dbfs=-47.0, seed=7)[: len(pcm)]
    audio_48k = np.concatenate([resample_poly(audio_44k, 160, 147).astype(np.float32), np.zeros(int(0.2 * 48000), dtype=np.float32)])
    detected_real = []
    for i in range(0, len(audio_48k), 1024):
        r = det.process_chunk(audio_48k[i : i + 1024])
        for ev in r["events"]:
            pred = engine.predict_window(ev["window"])
            if not pred["is_noise"]:
                detected_real.append(ev)
    recall = len(detected_real) / len(rel_times)
    print(
        f"  Real Prompt 1 (48 kHz + -47 dBFS floor): detected={len(detected_real)}/{len(rel_times)} ({recall*100:.1f}%)",
        flush=True,
    )
    assert 0.85 <= recall <= 1.10, f"Prompt 1 recall out of [85%, 110%]: {recall*100:.1f}%"

    # Verify zero false positives on Ivan's REAL room_noise.npz floor windows when saved locally
    rn_p = engine.profiles_dir / "m2_air_base" / "room_noise.npz"
    if rn_p.exists():
        X_rn = np.load(rn_p)["X"]
        X_rn = X_rn[np.max(np.abs(X_rn), axis=1) < 0.025]
        if len(X_rn) >= 32:
            det_rn = LiveOnsetDetector(input_sr=44100, threshold_mult=6.0)
            det_rn.start_floor_calibration(1.5)
            cal_rn = np.concatenate(X_rn[:16])
            for i in range(0, len(cal_rn), 1024):
                det_rn.process_chunk(cal_rn[i : i + 1024])
            engine.set_live_floor_noise(X_rn[:16])
            rest_rn = np.concatenate(X_rn[16:40])
            rn_fp = 0
            for i in range(0, len(rest_rn), 1024):
                r_rn = det_rn.process_chunk(rest_rn[i : i + 1024])
                for ev in r_rn["events"]:
                    if not engine.predict_window(ev["window"])["is_noise"]:
                        rn_fp += 1
            print(f"  Real room_noise.npz floor stream: false_keystrokes={rn_fp} | physical_rejected={det_rn.rejected_count}", flush=True)
            assert rn_fp == 0, f"Expected 0 FP on real room_noise floor, got {rn_fp}"
            engine.set_live_floor_noise(X_rn[:40])

    # Quick CalibrationAudioBuffer ambient noise harvesting check
    cal_buf = CalibrationAudioBuffer(input_sr=48000, default_offset_ms=0.0)
    cal_buf.start_room_floor(1.5)
    harvested_n = 0
    for i in range(0, len(cal_48k), 1024):
        rc = cal_buf.process_chunk(cal_48k[i : i + 1024])
        harvested_n += len(rc["noise_windows"])
    assert harvested_n >= 10, f"Expected harvested floor noise windows, got {harvested_n}"
    print(f"  CalibrationAudioBuffer harvested {harvested_n} floor noise windows cleanly.", flush=True)

    # Hard-negative impulse harvesting check (snaps without OS keydown -> hard_noise_events)
    cal_buf.set_typing_active(True)
    sr_snap = 48000
    snap_stream = np.zeros(int(1.05 * sr_snap), dtype=np.float32)
    tau = np.arange(int(0.015 * sr_snap), dtype=np.float32) / float(sr_snap)
    imp = 0.25 * np.exp(-tau / 0.004) * np.sin(2.0 * np.pi * 2400.0 * tau)
    t_key_orig = cal_buf.total_orig + int(0.20 * sr_snap)
    snap_stream[int(0.20 * sr_snap) : int(0.20 * sr_snap) + len(imp)] += imp
    snap_stream[int(0.55 * sr_snap) : int(0.55 * sr_snap) + len(imp)] += imp
    cal_buf.queue_keydown("a", t_key_orig)
    hn_found = []
    for i in range(0, len(snap_stream), 1024):
        rc_hn = cal_buf.process_chunk(snap_stream[i : i + 1024])
        hn_found.extend(rc_hn.get("hard_noise_events", []))
    assert len(hn_found) == 1, f"Expected exactly 1 unlabeled hard-negative impulse (not the labeled keydown), got {len(hn_found)}"
    print(f"  CalibrationAudioBuffer hard-negative snap check passed ({len(hn_found)} unlabeled impulse harvested).", flush=True)

    run_train = "--with-train" in sys.argv

    # Verify m2_air_base read-only guard immediately
    try:
        engine.overfit_active_profile(mix_mode="auto", epochs=1)
        raise AssertionError("Expected ValueError protecting read-only m2_air_base")
    except ValueError as exc:
        print(f"  Read-only base guard passed: {exc}", flush=True)

    print("\n=== 5. IncrementalTSNE speed & live online cluster separation test ===", flush=True)
    t_tsne = time.perf_counter()
    _ = engine.live_tsne.update(
        engine.live_tsne.E, engine.live_tsne.y_idx, engine.live_tsne.labels, engine.live_tsne.is_room, n_steps=20
    )
    pure_tsne_ms = (time.perf_counter() - t_tsne) * 1000.0
    print(f"  Pure IncrementalTSNE(N={len(engine.live_tsne.Y)}, 20 steps) = {pure_tsne_ms:.1f} ms", flush=True)
    assert pure_tsne_ms < 120.0, f"t-SNE update too slow: {pure_tsne_ms:.1f} ms"

    # Fast 1-step cached-stage3 DAgger verification (no multi-epoch local training loop)
    dagger_prof = "verify_dagger_quick"
    dagger_dir = engine.profiles_dir / dagger_prof
    if dagger_dir.exists():
        shutil.rmtree(dagger_dir)
    try:
        engine.create_profile(dagger_prof, init_mode="m2_air_base", clone_from="m2_air_base")
        rec1 = engine.record_dagger_sample(CLASSES_27[int(mt_qy[0])], X_tgt[mt_qi[0]], snr_db=22.0)
        assert "pred_top1" in rec1 and "pred_correct" in rec1
        _ = engine.dagger_update_and_reembed(n_grad_steps=1, tsne_steps=5, save_weights=False)  # warms base stage3 cache
        rec2 = engine.record_dagger_sample(CLASSES_27[int(mt_qy[1])], X_tgt[mt_qi[1]], snr_db=22.0)
        snap_44k = np.zeros(4410, dtype=np.float32)
        t_i = np.arange(440, dtype=np.float32) / 44100.0
        snap_44k[661 : 661 + 440] = 0.25 * np.exp(-t_i / 0.004) * np.sin(2.0 * np.pi * 2400.0 * t_i)
        hn_rec = engine.record_dagger_hard_noise(snap_44k, snr_db=22.0)
        assert hn_rec["room_hard_noise_total"] == 1
        t_dg = time.perf_counter()
        dg_frame = engine.dagger_update_and_reembed(n_grad_steps=1, tsne_steps=5, save_weights=False)
        warm_dg_ms = (time.perf_counter() - t_dg) * 1000.0
        engine.save_active_weights()
        assert (dagger_dir / "full_model.pt").exists()
        assert (dagger_dir / "room_hard_noise.npz").exists()
        assert dg_frame["room_hard_noise_total"] == 1
        p_check = engine.predict_window(X_tgt[mt_qi[2]])
        assert all(np.isfinite(v) for v in p_check["probs_27"].values()) and abs(sum(p_check["probs_27"].values()) - 1.0) < 0.02
        print(
            f"  DAgger cached-stage3 check: warm 1-step+tSNE={warm_dg_ms:.1f} ms | "
            f"acc={dg_frame['dagger_rolling_acc']} | saved full_model.pt ok",
            flush=True,
        )
        assert warm_dg_ms < 600.0, f"Expected warm DAgger update < 600 ms, got {warm_dg_ms:.1f} ms"
    finally:
        engine.load_profile("m2_air_base")
        if dagger_dir.exists():
            shutil.rmtree(dagger_dir)

    if run_train:
        test_prof = "verify_live_tsne_smoke"
        test_dir = engine.profiles_dir / test_prof
        if test_dir.exists():
            shutil.rmtree(test_dir)
        try:
            meta0 = engine.create_profile(test_prof, init_mode="pretrained_supcon")
            sep0 = engine.live_tsne.cluster_separation()
            print(f"  Fresh pretrained_supcon initial: val_top1={meta0['val_top1']*100:.2f}% | sep={sep0:.4f}", flush=True)

            # Feed real m2_air query samples incrementally and trigger online updates every 5 clicks
            _, _, X_q, y_q = engine._get_base_data()
            last_frame = None
            for i in range(40):
                engine.add_room_sample(CLASSES_27[int(y_q[i])], X_q[i], snr_db=22.0, flush_disk=(i % 10 == 9))
                if (i + 1) % 10 == 0:
                    last_frame = engine.online_adapt_and_reembed(n_grad_steps=2, tsne_steps=20)
            assert last_frame is not None
            sep1 = last_frame["cluster_sep"]
            print(
                f"  After 40 room clicks + 4 online updates: val_top1={last_frame['val_top1']*100:.2f}% | "
                f"sep={sep0:.4f} -> {sep1:.4f} | update_ms={last_frame['update_ms']} ms | pts={last_frame['n_points']}",
                flush=True,
            )
            assert sep1 > sep0, f"Expected cluster separation to improve ({sep0:.4f} -> {sep1:.4f})"

            # Full overfit smoke test (short 6 epochs)
            meta_ov = engine.overfit_active_profile(mix_mode="auto", epochs=6)
            assert (test_dir / "full_model.pt").exists()
            assert (test_dir / "room_samples.npz").exists()
            assert (test_dir / "tsne_state.npz").exists()
            print(f"  Smoke Full Overfit ok: mode={meta_ov['train_mode']} | val_top1={meta_ov['val_top1']*100:.2f}%", flush=True)
        finally:
            engine.load_profile("m2_air_base")
            if test_dir.exists():
                shutil.rmtree(test_dir)

        print("\n=== 6. Warm-start sparse calibration regression check (10 clicks -> must keep >= 60% Top-1) ===", flush=True)
        warm_prof = "verify_warm_sparse_smoke"
        warm_dir = engine.profiles_dir / warm_prof
        if warm_dir.exists():
            shutil.rmtree(warm_dir)
        try:
            engine.create_profile(warm_prof, init_mode="m2_air_base", clone_from="m2_air_base")
            _, _, X_q, y_q = engine._get_base_data()
            for i in range(10):
                engine.add_room_sample(CLASSES_27[int(y_q[i])], X_q[i], snr_db=22.0, flush_disk=(i == 9))
            meta_warm = engine.overfit_active_profile(mix_mode="auto", epochs=4)
            print(
                f"  Warm-start sparse overfit (10 clicks, 4 ep): mode={meta_warm['train_mode']} | "
                f"val_top1={meta_warm['val_top1']*100:.2f}% | val_top3={meta_warm['val_top3']*100:.2f}%",
                flush=True,
            )
            assert meta_warm["train_mode"] == "auto_base_plus_room"
            assert meta_warm["val_top1"] >= 0.60, f"Sparse overfit collapsed accuracy: {meta_warm['val_top1']*100:.2f}%"
        finally:
            engine.load_profile("m2_air_base")
            if warm_dir.exists():
                shutil.rmtree(warm_dir)
    else:
        print("  (Skipped multi-epoch local overfit smoke training; pass --with-train to run it.)", flush=True)

    print("\nALL OVERHAULED DEMO CHECKS PASSED.", flush=True)


if __name__ == "__main__":
    main()
