"""Build unified pretrain_v1 keystroke dataset on the VPS from raw public sources.

Reads from `datasets/raw/` (read-only) and writes canonical 44.1 kHz mono
float32 100 ms [-15 ms, +85 ms] waveform shards plus `manifest.parquet` to
`datasets/processed/pretrain_v1/`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import subprocess
import tempfile
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import imageio_ffmpeg
import numpy as np
import pandas as pd
import soundfile as sf
from scipy.signal import butter, correlate, find_peaks, resample_poly, sosfiltfilt


TARGET_SR = 44100
PRE_SAMPLES = 661  # 15 ms at 44100 Hz (661 / 44100 = 14.9887 ms)
WIN_SAMPLES = 4410  # 100 ms at 44100 Hz
POST_SAMPLES = WIN_SAMPLES - PRE_SAMPLES  # 3749 (~85.01 ms)
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

CORE_36 = set("0123456789abcdefghijklmnopqrstuvwxyz")

KEY_ALIASES = {
    ".": "dot",
    "(.)": "dot",
    "fullstop": "dot",
    "-": "dash",
    "(-)": "dash",
    "dash": "dash",
    "dash(-)": "dash",
    ",": "comma",
    "comma(,)": "comma",
    ";": "semicolon",
    "semicolon(;)": "semicolon",
    "'": "apostrophe",
    "apostrophe(')": "apostrophe",
    "`": "backtick",
    "backtick(`)": "backtick",
    "[": "bracket_open",
    "bracketopen([)": "bracket_open",
    "]": "bracket_close",
    "bracketclose(])": "bracket_close",
    "=": "equal",
    "equal(=)": "equal",
    "/": "slash",
    "\\": "backslash",
    "*": "asterisk",
    " ": "space",
    "spacebar": "space",
    "key.space": "space",
    "key.backspace": "backspace",
    "backspase": "backspace",
    "key.enter": "enter",
    "key.return": "enter",
    "key.tab": "tab",
    "key.esc": "esc",
    "key.delete": "delete",
    "key.shift": "shift",
    "key.shift_l": "lshift",
    "key.shift_r": "rshift",
    "lshift": "lshift",
    "rshift": "rshift",
    "key.ctrl": "ctrl",
    "key.ctrl_l": "lctrl",
    "key.ctrl_r": "rctrl",
    "lctrl": "lctrl",
    "rctrl": "rctrl",
    "key.alt": "alt",
    "key.alt_l": "lalt",
    "key.alt_r": "ralt",
    "key.alt_gr": "ralt",
    "lalt": "lalt",
    "altl": "lalt",
    "ralt": "ralt",
    "altlr": "ralt",
    "key.cmd": "cmd",
    "key.cmd_l": "lcmd",
    "key.cmd_r": "rcmd",
    "lcmd": "lcmd",
    "key.caps_lock": "caps_lock",
    "caps": "caps_lock",
    "caps lock": "caps_lock",
    "capslock": "caps_lock",
    "key.left": "left",
    "neshanay lay chap": "left",
    "key.right": "right",
    "neshanay lay rast": "right",
    "key.down": "down",
    "neshanay xwarawa": "down",
    "key.up": "up",
    "nishanay sarawa": "up",
    "key.page_up": "page_up",
    "pg up": "page_up",
    "pgup": "page_up",
    "key.page_down": "page_down",
    "pg dn": "page_down",
    "pg down": "page_down",
    "pgdn": "page_down",
    "key.home": "home",
    "key.end": "end",
    "key.menu": "menu",
    "key.fn": "fn",
    "ç": "c_cedilla",
}


def normalize_key(raw_key: str) -> tuple[str, bool]:
    """Normalize raw key identifier into canonical token + 36-key core flag."""
    cleaned = "".join(
        ch for ch in raw_key if unicodedata.category(ch) != "Cf"
    ).strip()
    lower = cleaned.lower()
    if lower in KEY_ALIASES:
        tok = KEY_ALIASES[lower]
    elif len(lower) == 1 and lower in CORE_36:
        tok = lower
    elif lower.startswith("key."):
        tok = re.sub(r"[^a-z0-9_]+", "_", lower[4:]).strip("_") or "unknown"
    else:
        tok = re.sub(r"\s+", "_", lower) or "unknown"
    return tok, tok in CORE_36


def decode_skaid_audio(path: Path) -> tuple[np.ndarray, int, int]:
    """Decode SKAID M4A/WAV to mono float32 at native sample rate via FFmpeg."""
    probe = subprocess.run(
        [FFMPEG, "-nostdin", "-hide_banner", "-i", str(path), "-map", "0:a:0", "-frames:a", "0", "-f", "null", "-"],
        capture_output=True,
        check=True,
    ).stderr.decode(errors="replace")
    stream = next(s for s in probe.splitlines() if "Stream #0:" in s and "Audio:" in s)
    match = re.search(r"Audio: (\w+).*?, (\d+) Hz, (mono|stereo),", stream)
    if not match:
        raise ValueError(f"Unrecognized audio stream in {path}: {stream}")
    sr = int(match.group(2))
    channels = {"mono": 1, "stereo": 2}[match.group(3)]

    cmd = [
        FFMPEG, "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
        "-i", str(path), "-map", "0:a:0", "-f", "f32le", "-c:a", "pcm_f32le", "-",
    ]
    chunks = []
    with tempfile.TemporaryFile() as errs, subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errs) as proc:
        while True:
            buf = proc.stdout.read(65536 * channels * 4)
            if not buf:
                break
            chunks.append(np.frombuffer(buf, dtype="<f4").reshape(-1, channels))
        if proc.wait():
            errs.seek(0)
            raise ValueError(errs.read(400).decode(errors="replace"))
    audio = np.concatenate(chunks, axis=0)
    return audio.mean(axis=1).astype(np.float32), sr, channels


def load_wav_mono(path: Path) -> tuple[np.ndarray, int, int, str]:
    """Load WAV via soundfile, returning mono float32, sr, orig_channels, pcm16_md5."""
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    quantized = np.rint(data * 32768.0).clip(-32768, 32767).astype("<i2")
    pcm16_md5 = hashlib.md5(quantized.tobytes()).hexdigest()
    return data.mean(axis=1).astype(np.float32), int(sr), int(data.shape[1]), pcm16_md5


def resample_to_target(mono: np.ndarray, orig_sr: int) -> np.ndarray:
    """Polyphase resample mono float32 waveform to TARGET_SR."""
    if orig_sr == TARGET_SR:
        return mono.astype(np.float32, copy=False)
    g = math.gcd(TARGET_SR, orig_sr)
    return resample_poly(mono, TARGET_SR // g, orig_sr // g).astype(np.float32)


def highpass_signal(x: np.ndarray, sr: int = TARGET_SR, cutoff: float = 500.0) -> np.ndarray:
    """Zero-phase 3rd-order Butterworth high-pass filter."""
    sos = butter(3, cutoff, btype="highpass", fs=sr, output="sos")
    return sosfiltfilt(sos, x).astype(np.float32)


def detect_isolated_peaks(
    mono_44k: np.ndarray,
    hp_44k: np.ndarray,
    min_dist_ms: float = 340.0,
    rel_thresh: float = 0.14,
) -> tuple[np.ndarray, float]:
    """Detect clean isolated keystroke peaks in 44.1 kHz mono audio."""
    hop = 44  # ~1 ms at 44100 Hz
    n_frames = len(hp_44k) // hop
    rms = np.sqrt(np.mean(hp_44k[: n_frames * hop].reshape(n_frames, hop) ** 2, axis=1) + 1e-18)
    med = float(np.median(rms))
    mad = float(np.median(np.abs(rms - med)))
    floor_rms = float(np.percentile(rms, 25))

    min_dist_frames = max(1, round(min_dist_ms * TARGET_SR / (1000.0 * hop)))
    cand_pks, cand_props = find_peaks(rms, height=max(med * 3.0, 1e-5), distance=min_dist_frames)
    if cand_pks.size == 0:
        return np.array([], dtype=np.int64), max(med, 1e-9)

    amps_desc = np.sort(cand_props["peak_heights"])[::-1]
    ref_amp = float(amps_desc[min(10, len(amps_desc) - 1)])
    thr = max(rel_thresh * ref_amp, med + 8.0 * mad, 1e-5)

    sel_pks = cand_pks[cand_props["peak_heights"] >= thr]
    # Refine each frame peak to exact |hp_44k| maximum within +-2 ms
    refined = []
    half_win = round(0.002 * TARGET_SR)
    for pf in sel_pks:
        center = int(pf * hop + hop // 2)
        lo = max(0, center - half_win)
        hi = min(len(hp_44k), center + half_win + 1)
        exact = lo + int(np.argmax(np.abs(hp_44k[lo:hi])))
        refined.append(exact)
    return np.array(refined, dtype=np.int64), max(floor_rms, 1e-9)


def extract_window(mono_44k: np.ndarray, peak_idx: int, allow_pad: bool = False) -> tuple[np.ndarray | None, int]:
    """Extract 4410-sample [-15ms, +85ms] window around peak_idx."""
    start = peak_idx - PRE_SAMPLES
    end = peak_idx + POST_SAMPLES
    if start >= 0 and end <= len(mono_44k):
        return mono_44k[start:end].astype(np.float32, copy=True), 0
    if not allow_pad:
        return None, 0
    pad_left = max(0, -start)
    pad_right = max(0, end - len(mono_44k))
    seg = mono_44k[max(0, start) : min(len(mono_44k), end)]
    out = np.pad(seg, (pad_left, pad_right), mode="constant").astype(np.float32)
    return out, int(pad_left + pad_right)


def window_metrics(win: np.ndarray, hp_win: np.ndarray, floor_hp_rms: float) -> dict:
    """Compute RMS dBFS, peak_abs, clip_count, and high-pass peak-frame SNR (dB)."""
    rms = float(np.sqrt(np.mean(win ** 2) + 1e-18))
    rms_dbfs = 20.0 * math.log10(max(rms, 1e-9))
    peak_abs = float(np.max(np.abs(win)))
    clip_count = int(np.sum(np.abs(win) >= 0.99))
    # 5 ms peak RMS around target center (sample 661)
    lo = max(0, PRE_SAMPLES - 110)
    hi = min(len(hp_win), PRE_SAMPLES + 111)
    peak_rms = float(np.sqrt(np.mean(hp_win[lo:hi] ** 2) + 1e-18))
    snr_db = 20.0 * math.log10(max(peak_rms, 1e-9) / max(floor_hp_rms, 1e-9))
    return {
        "rms_dbfs": round(rms_dbfs, 4),
        "peak_abs": round(peak_abs, 6),
        "snr_db": round(snr_db, 4),
        "clip_count": clip_count,
    }


def window_md5(win: np.ndarray) -> str:
    """MD5 of quantized int16 representation for exact deduplication checks."""
    q = np.rint(win * 32768.0).clip(-32768, 32767).astype("<i2")
    return hashlib.md5(q.tobytes()).hexdigest()


def make_row(
    sample_id: str,
    source_dataset: str,
    device_id: str,
    channel_id: str,
    session_id: str,
    raw_file: str,
    key_label: str,
    in_core: bool,
    orig_sr: int,
    orig_channels: int,
    peak_idx_44k: int,
    prev_gap_ms: float,
    next_gap_ms: float,
    metrics: dict,
    shard_file: str,
    row_idx: int,
) -> dict:
    peak_s = peak_idx_44k / TARGET_SR
    return {
        "sample_id": sample_id,
        "source_dataset": source_dataset,
        "device_id": device_id,
        "channel_id": channel_id,
        "session_id": session_id,
        "raw_file": raw_file,
        "key_label": key_label,
        "in_36key_core": bool(in_core),
        "orig_sr": int(orig_sr),
        "orig_channels": int(orig_channels),
        "peak_time_s": round(peak_s, 6),
        "window_start_s": round((peak_idx_44k - PRE_SAMPLES) / TARGET_SR, 6),
        "window_end_s": round((peak_idx_44k + POST_SAMPLES) / TARGET_SR, 6),
        "prev_gap_ms": round(float(prev_gap_ms), 3) if math.isfinite(prev_gap_ms) else float("nan"),
        "next_gap_ms": round(float(next_gap_ms), 3) if math.isfinite(next_gap_ms) else float("nan"),
        "rms_dbfs": metrics["rms_dbfs"],
        "peak_abs": metrics["peak_abs"],
        "snr_db": metrics["snr_db"],
        "clip_count": metrics["clip_count"],
        "shard_file": shard_file,
        "row_idx": int(row_idx),
    }


def process_isolated_folder(
    files: list[Path],
    raw_root: Path,
    source_dataset: str,
    device_id_fn,
    channel_id_fn,
    session_id_fn,
    shard_file: str,
    seen_hashes: set[str],
    dedup_raw_pcm: bool = False,
    min_dist_ms: float = 340.0,
    rel_thresh: float = 0.14,
) -> tuple[list[np.ndarray], list[dict], dict]:
    """Process a list of per-key WAV recordings with onset detection."""
    waveforms = []
    rows = []
    per_file_counts = {}
    seen_raw_pcm = set()
    dup_raw_skipped = []
    dup_win_skipped = 0
    edge_skipped = 0

    for path in sorted(files):
        rel = str(path.relative_to(raw_root))
        mono, orig_sr, orig_ch, pcm_md5 = load_wav_mono(path)
        if dedup_raw_pcm:
            if pcm_md5 in seen_raw_pcm:
                dup_raw_skipped.append(rel)
                continue
            seen_raw_pcm.add(pcm_md5)

        mono_44k = resample_to_target(mono, orig_sr)
        hp_44k = highpass_signal(mono_44k)
        peaks, floor_hp = detect_isolated_peaks(
            mono_44k, hp_44k, min_dist_ms=min_dist_ms, rel_thresh=rel_thresh
        )
        key_tok, in_core = normalize_key(path.stem)
        per_file_counts[rel] = {"key": key_tok, "peaks_detected": int(len(peaks)), "extracted": 0}

        for idx, pk in enumerate(peaks):
            win, _ = extract_window(mono_44k, int(pk), allow_pad=False)
            if win is None:
                edge_skipped += 1
                continue
            h = window_md5(win)
            if h in seen_hashes:
                dup_win_skipped += 1
                continue
            seen_hashes.add(h)

            hp_win = hp_44k[int(pk) - PRE_SAMPLES : int(pk) + POST_SAMPLES]
            met = window_metrics(win, hp_win, floor_hp)
            prev_gap = ((int(pk) - int(peaks[idx - 1])) * 1000.0 / TARGET_SR) if idx > 0 else float("inf")
            next_gap = ((int(peaks[idx + 1]) - int(pk)) * 1000.0 / TARGET_SR) if idx + 1 < len(peaks) else float("inf")
            r_idx = len(waveforms)
            waveforms.append(win)
            rows.append(
                make_row(
                    sample_id=f"{source_dataset}_{r_idx:06d}",
                    source_dataset=source_dataset,
                    device_id=device_id_fn(path),
                    channel_id=channel_id_fn(path),
                    session_id=session_id_fn(path),
                    raw_file=rel,
                    key_label=key_tok,
                    in_core=in_core,
                    orig_sr=orig_sr,
                    orig_channels=orig_ch,
                    peak_idx_44k=int(pk),
                    prev_gap_ms=prev_gap,
                    next_gap_ms=next_gap,
                    metrics=met,
                    shard_file=shard_file,
                    row_idx=r_idx,
                )
            )
            per_file_counts[rel]["extracted"] += 1

    stats = {
        "files_input": len(files),
        "dup_raw_skipped": dup_raw_skipped,
        "dup_win_skipped": dup_win_skipped,
        "edge_skipped": edge_skipped,
        "total_extracted": len(rows),
        "per_file": per_file_counts,
    }
    return waveforms, rows, stats


def process_pinto(raw_root: Path, shard_file: str, seen_hashes: set[str]) -> tuple[list[np.ndarray], list[dict], dict]:
    """Ingest Pinto v8 single-press clips across LowP/MediumP/HighP."""
    base = raw_root / "pinto_v8/extracted/dataset"
    meta_rows = []
    with (base / "dataset-details.csv").open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f, delimiter=";"):
            meta_rows.append(r)

    waveforms, rows = [], []
    padded_count = 0
    dup_win_skipped = 0

    for mr in meta_rows:
        wav_path = base / mr["Folder"].strip() / mr["FileName"].strip()
        rel = str(wav_path.relative_to(raw_root))
        mono, orig_sr, orig_ch, _ = load_wav_mono(wav_path)
        mono_44k = resample_to_target(mono, orig_sr)
        hp_44k = highpass_signal(mono_44k)

        # Find peak 1 ms RMS frame, then exact sample max |hp| within +-2 ms
        hop = 44
        n_frames = max(1, len(hp_44k) // hop)
        rms = np.sqrt(np.mean(hp_44k[: n_frames * hop].reshape(n_frames, hop) ** 2, axis=1) + 1e-18)
        floor_hp = float(np.percentile(rms, 20))
        pf = int(np.argmax(rms))
        center = pf * hop + hop // 2
        half_w = round(0.002 * TARGET_SR)
        lo = max(0, center - half_w)
        hi = min(len(hp_44k), center + half_w + 1)
        peak_idx = lo + int(np.argmax(np.abs(hp_44k[lo:hi])))

        win, pad_n = extract_window(mono_44k, peak_idx, allow_pad=True)
        if pad_n > 0:
            padded_count += 1
        h = window_md5(win)
        if h in seen_hashes:
            dup_win_skipped += 1
            continue
        seen_hashes.add(h)

        # Pad hp_44k equivalently for window_metrics
        pad_l = max(0, PRE_SAMPLES - peak_idx)
        pad_r = max(0, (peak_idx + POST_SAMPLES) - len(hp_44k))
        hp_seg = hp_44k[max(0, peak_idx - PRE_SAMPLES) : min(len(hp_44k), peak_idx + POST_SAMPLES)]
        hp_win = np.pad(hp_seg, (pad_l, pad_r), mode="constant").astype(np.float32)
        met = window_metrics(win, hp_win, max(floor_hp, 1e-9))

        key_tok, in_core = normalize_key(mr["Key"])
        r_idx = len(waveforms)
        waveforms.append(win)
        rows.append(
            make_row(
                sample_id=f"pinto_v8_{r_idx:06d}",
                source_dataset="pinto_v8",
                device_id="pinto_hp_victus",
                channel_id=f"earphone_{mr['Pressure'].strip().lower()}",
                session_id=f"pinto_{mr['Folder'].strip()}",
                raw_file=rel,
                key_label=key_tok,
                in_core=in_core,
                orig_sr=orig_sr,
                orig_channels=orig_ch,
                peak_idx_44k=peak_idx,
                prev_gap_ms=float("inf"),
                next_gap_ms=float("inf"),
                metrics=met,
                shard_file=shard_file,
                row_idx=r_idx,
            )
        )

    return waveforms, rows, {
        "files_input": len(meta_rows),
        "padded_clips": padded_count,
        "dup_win_skipped": dup_win_skipped,
        "total_extracted": len(rows),
    }


def sync_and_extract_skaid(raw_root: Path, shard_file: str, seen_hashes: set[str]) -> tuple[list[np.ndarray], list[dict], dict]:
    """Verify audio-to-CSV clock sync for every SKAID recording, quarantine failures, and extract hits."""
    demo_path = raw_root / "skaid/archives/all_participants_demographics.csv"
    with demo_path.open(encoding="utf-8-sig") as f:
        demo_map = {
            r["Session ID"].strip().replace("qt_session_", "qt_"): r
            for r in csv.DictReader(f)
        }

    rec_root = raw_root / "skaid/extracted/Participant_Recordings_zip/Participant Recordings"
    log_root = raw_root / "skaid/extracted/Keystroke_Logs_zip/Keystroke Logs"

    sync_records = []
    quarantined_files = []
    waveforms, rows = [], []
    dup_win_skipped = 0

    for sid in sorted(demo_map.keys()):
        sdir = rec_root / sid
        csv_path = log_root / f"{sid}.csv"
        if not sdir.exists():
            quarantined_files.append({"session_id": sid, "file": None, "reason": "missing_audio_directory"})
            sync_records.append({"session_id": sid, "phase": "all", "status": "quarantined", "reason": "missing_audio_directory"})
            continue

        # Load press events grouped by Phase
        presses_by_phase = defaultdict(list)
        with csv_path.open(encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if (row.get("Event") or "").strip().lower() == "press":
                    ph = (row.get("Phase") or "").strip()
                    ts = float(row["Timestamp (ms)"])
                    presses_by_phase[ph].append((ts, (row.get("Key") or "")))
        for ph in presses_by_phase:
            presses_by_phase[ph].sort(key=lambda x: x[0])

        audio_files = sorted(sdir.iterdir())
        # Check for duplicate .wav alongside .m4a (qt_1748184742062_free_form.wav)
        m4a_stems = {af.stem for af in audio_files if af.suffix.lower() == ".m4a"}
        for af in audio_files:
            rel = str(af.relative_to(raw_root))
            if af.suffix.lower() == ".wav" and af.stem in m4a_stems:
                quarantined_files.append({"session_id": sid, "file": rel, "reason": "duplicate_16khz_wav_encoding_of_m4a"})
                sync_records.append({"session_id": sid, "file": rel, "status": "excluded_duplicate_encoding", "reason": "duplicate_16khz_wav_encoding_of_m4a"})
                continue

            if af.name.endswith("_email_1.m4a"):
                phase_name = "Phase 1"
                channel_id = "skaid_email"
            elif af.name.endswith("_free_form.m4a") or af.name.endswith("_free_form.wav"):
                phase_name = "Phase 2"
                channel_id = "skaid_free_form"
            else:
                quarantined_files.append({"session_id": sid, "file": rel, "reason": "unknown_phase_filename"})
                sync_records.append({"session_id": sid, "file": rel, "status": "quarantined", "reason": "unknown_phase_filename"})
                continue

            events = presses_by_phase.get(phase_name, [])
            if len(events) < 10:
                quarantined_files.append({"session_id": sid, "file": rel, "reason": "too_few_press_events"})
                sync_records.append({"session_id": sid, "file": rel, "status": "quarantined", "reason": "too_few_press_events"})
                continue

            mono_nat, orig_sr, orig_ch = decode_skaid_audio(af)
            mono_44k = resample_to_target(mono_nat, orig_sr)
            hp_44k = highpass_signal(mono_44k)

            # 2 ms RMS envelope for fast global cross-correlation
            hop2 = round(TARGET_SR * 0.002)  # 88 samples (~1.995 ms)
            step_ms = hop2 * 1000.0 / TARGET_SR
            n_f2 = len(hp_44k) // hop2
            env2 = np.sqrt(np.mean(hp_44k[: n_f2 * hop2].reshape(n_f2, hop2) ** 2, axis=1) + 1e-18)
            med2 = max(float(np.median(env2)), 1e-7)
            feat_env = np.log1p(env2 / med2)
            feat_env -= feat_env.mean()

            # Build CSV press impulse train relative to first press
            t0_ms = events[0][0]
            rel_ms = np.array([e[0] - t0_ms for e in events], dtype=np.float64)
            span_frames = int(math.ceil(rel_ms[-1] / step_ms)) + 5
            imp = np.zeros(span_frames, dtype=np.float64)
            for t_ms in rel_ms:
                fi = int(round(t_ms / step_ms))
                for off, w in ((-2, 0.25), (-1, 0.6), (0, 1.0), (1, 0.6), (2, 0.25)):
                    if 0 <= fi + off < span_frames:
                        imp[fi + off] += w
            imp -= imp.mean()

            # Full cross-correlation: lag k corresponds to alignment where feat_env[lag:] matches imp
            cc = correlate(feat_env, imp, mode="valid", method="fft")
            if len(cc) < 5:
                # Audio shorter than CSV span -> fallback to full mode
                cc_full = correlate(feat_env, imp, mode="full", method="fft")
                lags = np.arange(-(len(imp) - 1), len(feat_env))
                best_i = int(np.argmax(cc_full))
                best_lag = int(lags[best_i])
                cc_std = float(np.std(cc_full)) or 1.0
                xcorr_z = float((cc_full[best_i] - np.mean(cc_full)) / cc_std)
            else:
                best_lag = int(np.argmax(cc))
                cc_std = float(np.std(cc)) or 1.0
                xcorr_z = float((cc[best_lag] - np.mean(cc)) / cc_std)

            delta_ms = best_lag * step_ms

            # 1 ms RMS envelope for precise per-press alignment
            hop1 = 44  # ~1 ms
            n_f1 = len(hp_44k) // hop1
            rms1 = np.sqrt(np.mean(hp_44k[: n_f1 * hop1].reshape(n_f1, hop1) ** 2, axis=1) + 1e-18)
            floor_hp = max(float(np.percentile(rms1, 25)), 1e-9)

            search_rad = round(0.035 * TARGET_SR)  # +-35 ms
            half_ref = round(0.002 * TARGET_SR)

            hit_offsets_ms = []
            refined_list = []
            for idx_ev, (ts_ms, raw_k) in enumerate(events):
                expected_s = (ts_ms - t0_ms + delta_ms) / 1000.0
                expected_idx = round(expected_s * TARGET_SR)
                if expected_idx < PRE_SAMPLES or expected_idx >= len(hp_44k) - POST_SAMPLES:
                    refined_list.append(None)
                    continue
                lo_f = max(0, (expected_idx - search_rad) // hop1)
                hi_f = min(n_f1, (expected_idx + search_rad) // hop1 + 1)
                if hi_f <= lo_f:
                    refined_list.append(None)
                    continue
                local_rms = rms1[lo_f:hi_f]
                best_f = lo_f + int(np.argmax(local_rms))
                peak_rms = float(rms1[best_f])
                snr_local = 20.0 * math.log10(max(peak_rms, 1e-9) / floor_hp)

                center = best_f * hop1 + hop1 // 2
                s_lo = max(0, center - half_ref)
                s_hi = min(len(hp_44k), center + half_ref + 1)
                exact_idx = s_lo + int(np.argmax(np.abs(hp_44k[s_lo:s_hi])))

                off_ms = (exact_idx - expected_idx) * 1000.0 / TARGET_SR
                is_hit = snr_local >= 6.0
                if is_hit:
                    hit_offsets_ms.append(off_ms)
                refined_list.append((exact_idx, snr_local, raw_k, ts_ms))

            in_bounds = sum(1 for r in refined_list if r is not None)
            sync_hit_rate = len(hit_offsets_ms) / max(1, in_bounds)
            jitter_iqr_ms = (
                float(np.percentile(hit_offsets_ms, 75) - np.percentile(hit_offsets_ms, 25))
                if len(hit_offsets_ms) >= 5
                else 999.0
            )
            median_resid_ms = float(np.median(hit_offsets_ms)) if hit_offsets_ms else 0.0

            passed = (
                (float(rel_ms[-1] / 1000.0) >= 5.0)
                and (xcorr_z >= 5.0)
                and (sync_hit_rate >= 0.50)
                and (jitter_iqr_ms <= 25.0)
            )
            rec_info = {
                "session_id": sid,
                "file": rel,
                "phase": phase_name,
                "device_cat": demo_map[sid]["Device Used"].strip(),
                "n_press_csv": len(events),
                "in_bounds": in_bounds,
                "audio_dur_s": round(len(mono_44k) / TARGET_SR, 2),
                "csv_span_s": round(float(rel_ms[-1] / 1000.0), 2),
                "delta_ms": round(delta_ms, 2),
                "xcorr_zscore": round(xcorr_z, 2),
                "sync_hit_rate": round(sync_hit_rate, 4),
                "jitter_iqr_ms": round(jitter_iqr_ms, 2),
                "median_resid_ms": round(median_resid_ms, 2),
                "status": "accepted" if passed else "quarantined",
            }
            if not passed:
                reasons = []
                if float(rel_ms[-1] / 1000.0) < 5.0:
                    reasons.append(f"short_or_collapsed_csv_span({float(rel_ms[-1]/1000.0):.2f}s)")
                if xcorr_z < 5.0:
                    reasons.append(f"low_xcorr_z({xcorr_z:.2f})")
                if sync_hit_rate < 0.50:
                    reasons.append(f"low_hit_rate({sync_hit_rate:.3f})")
                if jitter_iqr_ms > 25.0:
                    reasons.append(f"high_jitter_iqr({jitter_iqr_ms:.2f}ms)")
                rec_info["reason"] = ",".join(reasons)
                quarantined_files.append({"session_id": sid, "file": rel, "reason": rec_info["reason"]})
                sync_records.append(rec_info)
                continue

            # Extract accepted keystrokes with SNR >= 3.0 dB, avoiding identical peak collisions
            dev_cat = demo_map[sid]["Device Used"].strip().lower()
            extracted_file = 0
            last_peak = -999999
            for idx_ev, item in enumerate(refined_list):
                if item is None:
                    continue
                exact_idx, snr_local, raw_k, ts_ms = item
                if snr_local < 3.0:
                    continue
                # Prevent two fast presses snapping to the same peak
                if abs(exact_idx - last_peak) < round(0.015 * TARGET_SR):
                    continue
                win, _ = extract_window(mono_44k, exact_idx, allow_pad=False)
                if win is None:
                    continue
                h = window_md5(win)
                if h in seen_hashes:
                    dup_win_skipped += 1
                    continue
                seen_hashes.add(h)
                last_peak = exact_idx

                hp_win = hp_44k[exact_idx - PRE_SAMPLES : exact_idx + POST_SAMPLES]
                met = window_metrics(win, hp_win, floor_hp)
                prev_gap = float(ts_ms - events[idx_ev - 1][0]) if idx_ev > 0 else float("inf")
                next_gap = float(events[idx_ev + 1][0] - ts_ms) if idx_ev + 1 < len(events) else float("inf")
                key_tok, in_core = normalize_key(raw_k)

                r_idx = len(waveforms)
                waveforms.append(win)
                rows.append(
                    make_row(
                        sample_id=f"skaid_{r_idx:06d}",
                        source_dataset="skaid",
                        device_id=f"skaid_{sid}",
                        channel_id=f"{channel_id}_{dev_cat}",
                        session_id=f"{sid}_{phase_name.lower().replace(' ', '')}",
                        raw_file=rel,
                        key_label=key_tok,
                        in_core=in_core,
                        orig_sr=orig_sr,
                        orig_channels=orig_ch,
                        peak_idx_44k=exact_idx,
                        prev_gap_ms=prev_gap,
                        next_gap_ms=next_gap,
                        metrics=met,
                        shard_file=shard_file,
                        row_idx=r_idx,
                    )
                )
                extracted_file += 1
            rec_info["extracted_windows"] = extracted_file
            sync_records.append(rec_info)

    audit = {
        "demographics_sessions": len(demo_map),
        "accepted_files": sum(1 for r in sync_records if r["status"] == "accepted"),
        "quarantined_count": len(quarantined_files),
        "quarantined": quarantined_files,
        "dup_win_skipped": dup_win_skipped,
        "total_extracted": len(rows),
        "records": sync_records,
    }
    return waveforms, rows, audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=Path("datasets/raw"))
    parser.add_argument("--out", type=Path, default=Path("datasets/processed/pretrain_v1"))
    args = parser.parse_args()

    shards_dir = args.out / "shards"
    shards_dir.mkdir(parents=True, exist_ok=True)
    seen_hashes: set[str] = set()
    all_rows: list[dict] = []
    seg_report = {}

    # 1. JBFH-Dev (Phone + Zoom)
    jbfh_phone_files = list((args.raw / "jbfh_dev/MBPWavs").glob("*.wav"))
    jbfh_zoom_files = list((args.raw / "jbfh_dev/Zoom").glob("*.wav"))
    wf_jp, rows_jp, st_jp = process_isolated_folder(
        jbfh_phone_files, args.raw, "jbfh_dev",
        lambda p: "jbfh_mbp_phone", lambda p: "iphone_13_mini", lambda p: "jbfh_mbp_phone",
        "shards/jbfh_dev.npy", seen_hashes,
    )
    wf_jz, rows_jz, st_jz = process_isolated_folder(
        jbfh_zoom_files, args.raw, "jbfh_dev",
        lambda p: "jbfh_mbp_zoom", lambda p: "zoom", lambda p: "jbfh_mbp_zoom",
        "shards/jbfh_dev.npy", seen_hashes,
    )
    # Fix row_idx after combining phone + zoom into jbfh_dev.npy
    for i, r in enumerate(rows_jz):
        r["row_idx"] = len(wf_jp) + i
        r["sample_id"] = f"jbfh_dev_{r['row_idx']:06d}"
    wf_jbfh = np.stack(wf_jp + wf_jz).astype(np.float32)
    np.save(shards_dir / "jbfh_dev.npy", wf_jbfh)
    all_rows.extend(rows_jp + rows_jz)
    seg_report["jbfh_mbp_phone"] = {k: v for k, v in st_jp.items() if k != "per_file"}
    seg_report["jbfh_mbp_phone"]["keys_not_25"] = {
        k: v["extracted"] for k, v in st_jp["per_file"].items() if v["extracted"] != 25
    }
    seg_report["jbfh_mbp_zoom"] = {k: v for k, v in st_jz.items() if k != "per_file"}
    seg_report["jbfh_mbp_zoom"]["keys_not_25"] = {
        k: v["extracted"] for k, v in st_jz["per_file"].items() if v["extracted"] != 25
    }
    print("JBFH done:", len(rows_jp), "phone +", len(rows_jz), "zoom", flush=True)

    # 2. KAD (Raw mechanical only)
    kad_files = list((args.raw / "kad/mechanical_keyboard_dataset").glob("*.wav"))
    wf_kad_l, rows_kad, st_kad = process_isolated_folder(
        kad_files, args.raw, "kad",
        lambda p: "kad_mech", lambda p: "smartphone", lambda p: "kad_mech",
        "shards/kad.npy", seen_hashes,
    )
    np.save(shards_dir / "kad.npy", np.stack(wf_kad_l).astype(np.float32))
    all_rows.extend(rows_kad)
    counts_kad = [v["extracted"] for v in st_kad["per_file"].values()]
    seg_report["kad_mech"] = {
        **{k: v for k, v in st_kad.items() if k != "per_file"},
        "min_per_key": min(counts_kad),
        "max_per_key": max(counts_kad),
        "keys_not_25": {k: v["extracted"] for k, v in st_kad["per_file"].items() if v["extracted"] != 25},
    }
    print("KAD done:", len(rows_kad), flush=True)

    # 3. MKA v3 (6 designated platforms Raw data/, deduped)
    mka_root = args.raw / "mka_v3/extracted/MKA datasets"
    mka_files = []
    precut_counts = {}
    for plat in ["hp", "Lenovo", "MSI", "Mac", "Messenger", "Zoom"]:
        mka_files.extend(sorted((mka_root / plat / "Raw data").glob("*.wav")))
        precut_counts[plat] = len(list((mka_root / plat / "Sound Segment(wav)").rglob("*.wav")))
    wf_mka_l, rows_mka, st_mka = process_isolated_folder(
        mka_files, args.raw, "mka_v3",
        lambda p: f"mka_{p.parts[-3]}",
        lambda p: p.parts[-3].lower(),
        lambda p: f"mka_{p.parts[-3]}",
        "shards/mka_v3.npy", seen_hashes,
        dedup_raw_pcm=True,
    )
    np.save(shards_dir / "mka_v3.npy", np.stack(wf_mka_l).astype(np.float32))
    all_rows.extend(rows_mka)
    mka_by_plat = Counter(r["device_id"] for r in rows_mka)
    seg_report["mka_v3"] = {
        **{k: v for k, v in st_mka.items() if k != "per_file"},
        "source_choice": "Raw data/ (~25-30 presses/key vs 6 pre-cut clips/key in Sound Segment(wav)/)",
        "precut_wav_counts_by_platform": precut_counts,
        "extracted_by_device": dict(mka_by_plat),
    }
    print("MKA done:", len(rows_mka), dict(mka_by_plat), flush=True)

    # 4. Pinto v8
    wf_pinto_l, rows_pinto, st_pinto = process_pinto(args.raw, "shards/pinto_v8.npy", seen_hashes)
    np.save(shards_dir / "pinto_v8.npy", np.stack(wf_pinto_l).astype(np.float32))
    all_rows.extend(rows_pinto)
    seg_report["pinto_v8"] = st_pinto
    print("Pinto done:", len(rows_pinto), flush=True)

    # 5. SKAID (clock-synced + quarantined)
    wf_skaid_l, rows_skaid, skaid_audit = sync_and_extract_skaid(args.raw, "shards/skaid.npy", seen_hashes)
    np.save(shards_dir / "skaid.npy", np.stack(wf_skaid_l).astype(np.float32))
    all_rows.extend(rows_skaid)
    seg_report["skaid"] = {k: v for k, v in skaid_audit.items() if k != "records"}
    print("SKAID done:", len(rows_skaid), "accepted_files:", skaid_audit["accepted_files"], "quarantined:", skaid_audit["quarantined_count"], flush=True)

    # Write manifest.parquet and JSON summaries
    df = pd.DataFrame(all_rows)
    df.to_parquet(args.out / "manifest.parquet", index=False)

    summary = {
        "total_samples": int(len(df)),
        "core_36_samples": int(df["in_36key_core"].sum()),
        "unique_devices": int(df["device_id"].nunique()),
        "unique_keys": int(df["key_label"].nunique()),
        "by_source": df["source_dataset"].value_counts().to_dict(),
        "by_device": df["device_id"].value_counts().to_dict(),
        "sample_rate": TARGET_SR,
        "window_samples": WIN_SAMPLES,
        "pre_peak_samples": PRE_SAMPLES,
    }
    (args.out / "segmentation_counts.json").write_text(json.dumps(seg_report, indent=2) + "\n")
    (args.out / "skaid_sync_audit.json").write_text(json.dumps(skaid_audit, indent=2) + "\n")
    (args.out / "pretrain_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("BUILD_PRETRAIN_COMPLETE:", summary)


if __name__ == "__main__":
    main()
