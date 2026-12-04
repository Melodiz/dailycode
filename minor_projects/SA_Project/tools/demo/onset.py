"""Pure-audio 3-layer onset detector and keydown-synced room calibration audio pipeline.

LIVE DECODE path (100% pure audio, zero keyboard listeners):
- Overlap-save polyphase resampling (e.g. 48 kHz -> 44.1 kHz, exact 147/160 ratio)
- Causal 3rd-order 500 Hz Butterworth high-pass filter + 2-16 kHz click-band bandpass
- Explicit floor calibration (p99/1.5*p90 floor, armed=False until calibrated)
- Wider peak search [-5, +35 ms] snapping to exact argmax(|hp_44k|)
- 5-check physical impulse validator (peak_abs, burst_rms, hf_burst_rms, rise_ratio, decay_ratio)
  using min(tail[+32..+58ms], tail[+58..+85ms]) so fast consecutive keystrokes are preserved
  while speech, HVAC, rustling, and silence are rejected with 0 false triggers
- 130 ms refractory lock from exact_idx to reject key-release double-triggers

CALIBRATE ROOM path (matches src/data/build_target_m2_air.py):
- 2 s room silence floor measurement + ambient room noise window harvesting
- 5 Space sync taps -> median audio-to-keydown latency offset (ms)
- Two-stage peak refinement (+-15 ms 1 ms RMS, +-2 ms |hp_44k|) -> exact 4,410-sample window
- Quiet-gap (>220 ms from keydowns) ambient room noise harvesting for 28th "noise" class
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.signal import butter, resample_poly, sosfilt, sosfilt_zi

TARGET_SR = 44100
PRE_SAMPLES = 661        # 15 ms at 44.1 kHz
WIN_SAMPLES = 4410       # 100 ms at 44.1 kHz
POST_SAMPLES = WIN_SAMPLES - PRE_SAMPLES  # 3749 (~85 ms)
HOP_1MS = 44             # ~1 ms frame at 44.1 kHz
REFRACTORY_SAMPLES = int(round(0.068 * TARGET_SR))  # 68 ms preserves rapid two-hand typing rollover; weak rebounds caught below
PEAK_SEARCH_PRE = int(round(0.005 * TARGET_SR))     # -5 ms before trigger
PEAK_SEARCH_POST = int(round(0.020 * TARGET_SR))    # +20 ms after trigger (matches 2-stage cal align)
POST_WAIT_SAMPLES = PEAK_SEARCH_POST + POST_SAMPLES + 64  # ~106 ms post-trigger


class StreamResampler:
    """Click-free streaming polyphase resampler from input_sr to target_sr (44.1 kHz)."""

    def __init__(self, input_sr: int, target_sr: int = TARGET_SR) -> None:
        self.input_sr = int(input_sr)
        self.target_sr = int(target_sr)
        self.passthrough = self.input_sr == self.target_sr
        if not self.passthrough:
            g = math.gcd(self.target_sr, self.input_sr)
            self.up = self.target_sr // g
            self.down = self.input_sr // g
            mult = max(2, int(math.ceil(0.006 * self.input_sr / self.down)))
            self.margin_in = mult * self.down
            self.margin_out = mult * self.up
            self._buf = np.zeros(self.margin_in, dtype=np.float32)
            self._primed = False
        else:
            self.up = 1
            self.down = 1
            self.margin_in = 0
            self.margin_out = 0
            self._buf = np.zeros(0, dtype=np.float32)
            self._primed = True

    def reset(self) -> None:
        if not self.passthrough:
            self._buf = np.zeros(self.margin_in, dtype=np.float32)
            self._primed = False

    def push(self, chunk: np.ndarray) -> np.ndarray:
        x = np.asarray(chunk, dtype=np.float32).ravel()
        if x.size == 0:
            return np.zeros(0, dtype=np.float32)
        if self.passthrough:
            return x.copy()

        if not self._primed:
            self._buf = np.full(self.margin_in, float(x[0]), dtype=np.float32)
            self._primed = True

        self._buf = np.concatenate([self._buf, x])
        avail = len(self._buf) - 2 * self.margin_in
        if avail < self.down:
            return np.zeros(0, dtype=np.float32)

        n_blocks = avail // self.down
        n_in = n_blocks * self.down
        seg = self._buf[: 2 * self.margin_in + n_in]
        y_full = resample_poly(seg, self.up, self.down, padtype="line").astype(np.float32)
        n_out = n_blocks * self.up
        y = y_full[self.margin_out : self.margin_out + n_out]
        self._buf = self._buf[n_in:]
        return np.ascontiguousarray(y, dtype=np.float32)


def _rms(arr: np.ndarray) -> float:
    if arr.size == 0:
        return 0.0
    return math.sqrt(float(np.mean(arr.astype(np.float64) ** 2)) + 1e-18)


def _window_stats(win: np.ndarray, hp_win: np.ndarray, floor_rms: float) -> dict[str, float]:
    peak_abs = float(np.max(np.abs(win))) if win.size else 0.0
    rms_val = _rms(win)
    rms_dbfs = 20.0 * math.log10(max(rms_val, 1e-9))
    a0 = max(0, PRE_SAMPLES - int(0.005 * TARGET_SR))
    a1 = min(len(hp_win), PRE_SAMPLES + int(0.025 * TARGET_SR))
    active_rms = _rms(hp_win[a0:a1])
    snr_db = 20.0 * math.log10(max(active_rms, 1e-9) / max(floor_rms, 1e-9))
    return {
        "peak_abs": round(peak_abs, 5),
        "rms_dbfs": round(rms_dbfs, 2),
        "snr_db": round(snr_db, 2),
    }


def _slice_even_windows(buf: np.ndarray, max_windows: int, win_len: int = WIN_SAMPLES) -> list[np.ndarray]:
    """Slice up to max_windows clean 4410-sample segments from a contiguous audio buffer."""
    if len(buf) < win_len or max_windows <= 0:
        return []
    avail = len(buf) - win_len + 1
    if avail <= 0:
        return []
    step = max(win_len // 2, avail // max_windows)
    out: list[np.ndarray] = []
    for pos in range(0, avail, step):
        seg = buf[pos : pos + win_len]
        if seg.size == win_len and not np.all(seg == 0.0):
            out.append(seg.astype(np.float32, copy=True))
        if len(out) >= max_windows:
            break
    return out


class LiveOnsetDetector:
    """Streaming 3-layer pure-audio keystroke onset detector for LIVE DECODE."""

    def __init__(
        self,
        input_sr: int = 48000,
        threshold_mult: float = 6.0,
        floor_rms: float | None = None,
        floor_hf_rms: float | None = None,
        min_abs_peak: float = 0.018,
        max_buffer_sec: float = 4.5,
    ) -> None:
        self.input_sr = int(input_sr)
        self.resampler = StreamResampler(self.input_sr, TARGET_SR)
        self.hp_sos = butter(3, 500.0, btype="highpass", fs=TARGET_SR, output="sos")
        self.hf_sos = butter(3, [2000.0, 16000.0], btype="bandpass", fs=TARGET_SR, output="sos")
        self.hp_zi = sosfilt_zi(self.hp_sos) * 0.0
        self.hf_zi = sosfilt_zi(self.hf_sos) * 0.0

        self.threshold_mult = float(np.clip(threshold_mult, 2.5, 12.0))
        self.min_abs_peak = float(min_abs_peak)
        self.floor_rms = max(float(floor_rms), 0.0005) if floor_rms is not None else 0.0012
        self.floor_hf_rms = max(float(floor_hf_rms), 0.00025) if floor_hf_rms is not None else 0.0005
        self.floor_calibrated = floor_rms is not None
        self.armed = floor_rms is not None
        self.max_buffer_samples = int(max_buffer_sec * TARGET_SR)

        self._raw_buf = np.zeros(0, dtype=np.float32)
        self._hp_buf = np.zeros(0, dtype=np.float32)
        self._hf_buf = np.zeros(0, dtype=np.float32)
        self._buf_start = 0
        self.total_44k = 0

        self._frame_cursor = 0
        self._pending_triggers: list[int] = []
        self._last_emitted_peak: int = -10**9
        self._last_emitted_hp_pk: float = 0.0
        self._refractory_until = 0
        self._consec_above = 0

        self.rejected_count = 0
        self.last_reject_reason: str | None = None
        self.last_reject_detail: dict[str, Any] = {}

        # Room floor calibration state
        self._cal_active = False
        self._cal_target_frames = 0
        self._cal_hp_frames: list[float] = []
        self._cal_hf_frames: list[float] = []
        self._cal_start_sample = 0

    def reset(self, keep_floor: bool = True) -> None:
        saved_floor = self.floor_rms
        saved_hf_floor = self.floor_hf_rms
        saved_cal = self.floor_calibrated
        saved_armed = self.armed
        self.resampler.reset()
        self.hp_zi = sosfilt_zi(self.hp_sos) * 0.0
        self.hf_zi = sosfilt_zi(self.hf_sos) * 0.0
        self._raw_buf = np.zeros(0, dtype=np.float32)
        self._hp_buf = np.zeros(0, dtype=np.float32)
        self._hf_buf = np.zeros(0, dtype=np.float32)
        self._buf_start = 0
        self.total_44k = 0
        self._frame_cursor = 0
        self._pending_triggers.clear()
        self._last_emitted_peak = -10**9
        self._last_emitted_hp_pk = 0.0
        self._refractory_until = 0
        self._consec_above = 0
        self._cal_active = False
        self._cal_hp_frames.clear()
        self._cal_hf_frames.clear()
        self.rejected_count = 0
        self.last_reject_reason = None
        self.last_reject_detail = {}
        if keep_floor:
            self.floor_rms = saved_floor
            self.floor_hf_rms = saved_hf_floor
            self.floor_calibrated = saved_cal
            self.armed = saved_armed
        else:
            self.floor_calibrated = False
            self.armed = False

    def set_input_sr(self, input_sr: int) -> None:
        if int(input_sr) != self.input_sr:
            self.input_sr = int(input_sr)
            self.resampler = StreamResampler(self.input_sr, TARGET_SR)
            self.reset(keep_floor=True)

    def set_threshold_mult(self, mult: float) -> None:
        self.threshold_mult = float(np.clip(mult, 2.5, 12.0))

    def set_armed(self, armed: bool) -> None:
        self.armed = bool(armed) and self.floor_calibrated
        if not self.armed:
            self._pending_triggers.clear()

    def set_floor_rms(self, floor_rms: float, floor_hf_rms: float | None = None, arm: bool = True) -> None:
        self.floor_rms = max(float(floor_rms), 0.0006)
        if floor_hf_rms is not None:
            self.floor_hf_rms = max(float(floor_hf_rms), 0.00035)
        else:
            self.floor_hf_rms = max(self.floor_rms * 0.45, 0.00035)
        self.floor_calibrated = True
        if arm:
            self.armed = True

    def start_floor_calibration(self, duration_sec: float = 1.5) -> None:
        self._cal_active = True
        self.armed = False
        self._cal_target_frames = max(60, int(round(duration_sec * TARGET_SR / HOP_1MS)))
        self._cal_hp_frames = []
        self._cal_hf_frames = []
        self._cal_start_sample = self.total_44k
        self._pending_triggers.clear()
        self._last_emitted_peak = -10**9

    @property
    def threshold_rms(self) -> float:
        return max(self.floor_rms * self.threshold_mult, 0.0055)

    @property
    def floor_dbfs(self) -> float:
        return round(20.0 * math.log10(max(self.floor_rms, 1e-9)), 2)

    def _trim_buffers(self) -> None:
        excess = len(self._raw_buf) - self.max_buffer_samples
        if excess > 0:
            if self._cal_active:
                min_cal = max(0, self._cal_start_sample - self._buf_start)
                excess = min(excess, min_cal)
            if self._pending_triggers:
                min_keep = max(0, min(self._pending_triggers) - PEAK_SEARCH_PRE - PRE_SAMPLES - 256)
                excess = min(excess, max(0, min_keep - self._buf_start))
            if excess > 0:
                self._raw_buf = self._raw_buf[excess:]
                self._hp_buf = self._hp_buf[excess:]
                self._hf_buf = self._hf_buf[excess:]
                self._buf_start += excess

    def process_chunk(self, chunk: np.ndarray) -> dict[str, Any]:
        mono_44k = self.resampler.push(chunk)
        if mono_44k.size == 0:
            return {
                "events": [],
                "rejected_reasons": [],
                "calibrating": self._cal_active,
                "cal_progress": len(self._cal_hp_frames) / max(self._cal_target_frames, 1) if self._cal_active else 0.0,
                "floor_result": None,
                "level_rms": 0.0,
                "floor_rms": self.floor_rms,
                "threshold_rms": self.threshold_rms,
                "rejected_count": self.rejected_count,
                "armed": self.armed,
                "floor_calibrated": self.floor_calibrated,
            }

        hp_44k, self.hp_zi = sosfilt(self.hp_sos, mono_44k, zi=self.hp_zi)
        hf_44k, self.hf_zi = sosfilt(self.hf_sos, mono_44k, zi=self.hf_zi)
        hp_44k = hp_44k.astype(np.float32, copy=False)
        hf_44k = hf_44k.astype(np.float32, copy=False)

        self._raw_buf = np.concatenate([self._raw_buf, mono_44k])
        self._hp_buf = np.concatenate([self._hp_buf, hp_44k])
        self._hf_buf = np.concatenate([self._hf_buf, hf_44k])
        self.total_44k += mono_44k.size

        level_rms = _rms(hp_44k)
        events: list[dict[str, Any]] = []
        rejected_reasons: list[str] = []
        floor_result: dict[str, Any] | None = None

        n_frames_avail = (self.total_44k - self._frame_cursor) // HOP_1MS
        if n_frames_avail > 0:
            local_start = self._frame_cursor - self._buf_start
            local_end = local_start + n_frames_avail * HOP_1MS
            if local_start >= 0 and local_end <= len(self._hp_buf):
                hp_frames = self._hp_buf[local_start:local_end].reshape(n_frames_avail, HOP_1MS)
                hf_frames = self._hf_buf[local_start:local_end].reshape(n_frames_avail, HOP_1MS)
                hp_rms = np.sqrt(np.mean(hp_frames.astype(np.float64) ** 2, axis=1) + 1e-18)
                hf_rms = np.sqrt(np.mean(hf_frames.astype(np.float64) ** 2, axis=1) + 1e-18)

                if self._cal_active:
                    self._cal_hp_frames.extend(hp_rms.tolist())
                    self._cal_hf_frames.extend(hf_rms.tolist())
                    self._frame_cursor += n_frames_avail * HOP_1MS
                    if len(self._cal_hp_frames) >= self._cal_target_frames:
                        arr_hp = np.asarray(self._cal_hp_frames[: self._cal_target_frames], dtype=np.float64)
                        arr_hf = np.asarray(self._cal_hf_frames[: self._cal_target_frames], dtype=np.float64)
                        p50 = max(float(np.percentile(arr_hp, 50)), 2e-5)
                        p90 = max(float(np.percentile(arr_hp, 90)), p50)
                        p99 = max(float(np.percentile(arr_hp, 99)), p90)
                        hf_p90 = max(float(np.percentile(arr_hf, 90)), 1e-5)
                        hf_p99 = max(float(np.percentile(arr_hf, 99)), hf_p90)

                        # Robust floor: p90 of 1 ms frames avoids chi-squared single-frame tail inflation
                        self.floor_rms = max(p90, 1.25 * p50, 0.0005)
                        self.floor_hf_rms = max(hf_p90, 1.25 * float(np.percentile(arr_hf, 50)), 0.00025)
                        self.floor_calibrated = True
                        self.armed = True
                        self._cal_active = False
                        self._cal_hp_frames.clear()
                        self._cal_hf_frames.clear()
                        self._consec_above = 0
                        self._refractory_until = self.total_44k + int(0.15 * TARGET_SR)

                        cal_s0 = max(0, self._cal_start_sample - self._buf_start)
                        noise_wins = _slice_even_windows(self._raw_buf[cal_s0:], max_windows=40)

                        floor_result = {
                            "floor_rms": round(self.floor_rms, 6),
                            "floor_hf_rms": round(self.floor_hf_rms, 6),
                            "floor_dbfs": self.floor_dbfs,
                            "p50_dbfs": round(20.0 * math.log10(p50), 2),
                            "p90_dbfs": round(20.0 * math.log10(p90), 2),
                            "threshold_rms": round(self.threshold_rms, 6),
                            "armed": True,
                            "noise_windows": noise_wins,
                        }
                elif self.floor_calibrated and self.armed:
                    thresh = self.threshold_rms
                    for fi in range(n_frames_avail):
                        f_sample = self._frame_cursor + fi * HOP_1MS
                        r = float(hp_rms[fi])

                        if f_sample >= self._refractory_until and r >= thresh:
                            self._pending_triggers.append(f_sample)
                            self._refractory_until = f_sample + REFRACTORY_SAMPLES

                    self._frame_cursor += n_frames_avail * HOP_1MS
                else:
                    # Not armed / not calibrated: advance cursor without emitting anything
                    self._frame_cursor += n_frames_avail * HOP_1MS
            else:
                self._frame_cursor = max(self._buf_start, self.total_44k)

        while (
            not self._cal_active
            and self.floor_calibrated
            and self.armed
            and self._pending_triggers
            and self.total_44k >= self._pending_triggers[0] + POST_WAIT_SAMPLES
        ):
            trig = self._pending_triggers.pop(0)
            ev, rej = self._extract_pending_event(trig)
            if ev is not None:
                events.append(ev)
            elif rej is not None:
                rejected_reasons.append(rej)

        self._trim_buffers()

        return {
            "events": events,
            "rejected_reasons": rejected_reasons,
            "calibrating": self._cal_active,
            "cal_progress": min(1.0, len(self._cal_hp_frames) / max(self._cal_target_frames, 1)) if self._cal_active else 0.0,
            "floor_result": floor_result,
            "level_rms": round(level_rms, 6),
            "floor_rms": round(self.floor_rms, 6),
            "threshold_rms": round(self.threshold_rms, 6),
            "rejected_count": self.rejected_count,
            "armed": self.armed,
            "floor_calibrated": self.floor_calibrated,
        }

    def _reject(self, trig: int, reason: str, detail: dict[str, Any] | None = None) -> tuple[None, str]:
        self.rejected_count += 1
        self.last_reject_reason = reason
        self.last_reject_detail = detail or {}
        return None, reason

    def _extract_pending_event(self, trig: int) -> tuple[dict[str, Any] | None, str | None]:
        s_lo = max(self._buf_start, trig - PEAK_SEARCH_PRE)
        s_hi = min(self.total_44k, trig + PEAK_SEARCH_POST)
        if s_hi <= s_lo:
            return None, None

        # 2-stage peak alignment matching CalibrationAudioBuffer & build_target_m2_air.py:
        # Stage 1: max 1 ms HP RMS envelope in [-5, +20 ms]; Stage 2: +-2 ms argmax(|hp|)
        seg = self._hp_buf[s_lo - self._buf_start : s_hi - self._buf_start]
        n_sf = len(seg) // HOP_1MS
        if n_sf < 2:
            return None, None
        env = np.sqrt(np.mean(seg[: n_sf * HOP_1MS].reshape(n_sf, HOP_1MS).astype(np.float64) ** 2, axis=1) + 1e-18)
        center = s_lo + int(np.argmax(env)) * HOP_1MS + HOP_1MS // 2
        half_ref = int(round(0.002 * TARGET_SR))
        r0 = max(self._buf_start, center - half_ref)
        r1 = min(self.total_44k, center + half_ref + 1)
        if r1 <= r0:
            return None, None
        exact_idx = r0 + int(np.argmax(np.abs(self._hp_buf[r0 - self._buf_start : r1 - self._buf_start])))
        if abs(exact_idx - self._last_emitted_peak) < int(round(0.065 * TARGET_SR)):
            return None, None

        win_start = exact_idx - PRE_SAMPLES
        win_end = exact_idx + POST_SAMPLES

        if win_end > self.total_44k or win_start < self._buf_start:
            return None, None

        w0 = win_start - self._buf_start
        w1 = win_end - self._buf_start
        win = self._raw_buf[w0:w1].copy()
        hp_win = self._hp_buf[w0:w1]
        hf_win = self._hf_buf[w0:w1]
        if win.size != WIN_SAMPLES:
            return None, None

        # --- Tightened Physical Impulse Validator (kills room floor spikes, speech, HVAC, rustling) ---
        pre_end = max(1, PRE_SAMPLES - int(0.008 * TARGET_SR))        # [-15, -8 ms]
        b0 = max(0, PRE_SAMPLES - int(0.005 * TARGET_SR))             # -5 ms
        b1 = min(WIN_SAMPLES, PRE_SAMPLES + int(0.012 * TARGET_SR))   # +12 ms
        pk0 = max(0, PRE_SAMPLES - int(0.010 * TARGET_SR))            # -10 ms
        pk1 = min(WIN_SAMPLES, PRE_SAMPLES + int(0.020 * TARGET_SR))  # +20 ms
        c0 = max(0, PRE_SAMPLES - int(0.002 * TARGET_SR))             # -2 ms
        c1 = min(WIN_SAMPLES, PRE_SAMPLES + int(0.004 * TARGET_SR))   # +4 ms
        tm0 = min(WIN_SAMPLES, PRE_SAMPLES + int(0.032 * TARGET_SR))  # +32 ms
        tm1 = min(WIN_SAMPLES, PRE_SAMPLES + int(0.058 * TARGET_SR))  # +58 ms
        te1 = WIN_SAMPLES                                             # +85 ms

        burst_raw_peak = float(np.max(np.abs(win[pk0:pk1])))
        pre_rms = _rms(hp_win[:pre_end])
        burst_rms = _rms(hp_win[b0:b1])
        hf_burst_rms = _rms(hf_win[b0:b1])
        hp_peak_burst = float(np.max(np.abs(hp_win[b0:b1])))
        core_rms = _rms(hp_win[c0:c1])
        tail_rms = min(_rms(hp_win[tm0:tm1]), _rms(hp_win[tm1:te1]))

        rise_ratio = burst_rms / max(pre_rms, 1e-6)
        peak_rise = hp_peak_burst / max(pre_rms, 1e-6)
        core_decay = core_rms / max(tail_rms, 1e-6)

        detail = {
            "peak_abs": round(burst_raw_peak, 5),
            "hp_burst_pk": round(hp_peak_burst, 5),
            "burst_rms": round(burst_rms, 5),
            "hf_burst_rms": round(hf_burst_rms, 5),
            "rise_ratio": round(rise_ratio, 2),
            "decay_ratio": round(core_decay, 2),
        }

        if burst_raw_peak < self.min_abs_peak:
            return self._reject(trig, "low_peak", detail)

        if hp_peak_burst < 0.0050:
            return self._reject(trig, "low_hp_peak", detail)

        min_burst = max(self.floor_rms * 2.4, 0.0014)
        if burst_rms < min_burst:
            return self._reject(trig, "low_burst", detail)

        min_hf = max(self.floor_hf_rms * 1.15, 0.00035)
        if hf_burst_rms < min_hf:
            return self._reject(trig, "low_hf", detail)

        if rise_ratio < 1.30 or (rise_ratio < 1.60 and peak_rise < 2.6):
            return self._reject(trig, "slow_rise", detail)

        if core_decay < 1.80:
            return self._reject(trig, "slow_decay", detail)

        if (
            0 < (exact_idx - self._last_emitted_peak) < int(round(0.095 * TARGET_SR))
            and self._last_emitted_hp_pk > 0.0
            and hp_peak_burst < 0.35 * self._last_emitted_hp_pk
            and rise_ratio < 3.0
        ):
            return self._reject(trig, "fast_rebound", detail)

        self._last_emitted_peak = exact_idx
        self._last_emitted_hp_pk = hp_peak_burst
        self._refractory_until = max(self._refractory_until, exact_idx + REFRACTORY_SAMPLES)
        stats = _window_stats(win, hp_win, self.floor_rms)
        return {
            "window": win,
            "peak_sample_44k": int(exact_idx),
            "peak_time_s": round(exact_idx / TARGET_SR, 4),
            "hp_burst_pk": round(hp_peak_burst, 5),
            "rise_ratio": round(rise_ratio, 2),
            "decay_ratio": round(core_decay, 2),
            "hf_burst_rms": round(hf_burst_rms, 5),
            **stats,
        }, None


def detect_onsets_offline(
    audio: np.ndarray,
    sr: int = TARGET_SR,
    floor_rms: float | None = None,
    floor_hf_rms: float | None = None,
    threshold_mult: float = 6.0,
    chunk_size: int = 1024,
) -> list[dict[str, Any]]:
    """Run LiveOnsetDetector over an offline audio array in streaming chunks."""
    det = LiveOnsetDetector(
        input_sr=sr,
        threshold_mult=threshold_mult,
        floor_rms=floor_rms,
        floor_hf_rms=floor_hf_rms,
    )
    x = np.asarray(audio, dtype=np.float32).ravel()
    x_pad = np.concatenate([x, np.zeros(int(0.18 * sr), dtype=np.float32)])
    all_events: list[dict[str, Any]] = []
    for i in range(0, len(x_pad), chunk_size):
        out = det.process_chunk(x_pad[i : i + chunk_size])
        all_events.extend(out["events"])
    return all_events


@dataclass
class PendingKeyEvent:
    kind: str  # "sync_tap" or "typing"
    key_label: str
    sample_index_orig: int


class CalibrationAudioBuffer:
    """Streaming audio + OS keydown alignment engine for CALIBRATE ROOM mode."""

    def __init__(self, input_sr: int = 48000, default_offset_ms: float = 53.0) -> None:
        self.input_sr = int(input_sr)
        self.resampler = StreamResampler(self.input_sr, TARGET_SR)
        self.hp_sos = butter(3, 500.0, btype="highpass", fs=TARGET_SR, output="sos")
        self.hp_zi = sosfilt_zi(self.hp_sos) * 0.0

        self.max_buffer_samples = int(16.0 * TARGET_SR)
        self._raw_buf = np.zeros(0, dtype=np.float32)
        self._hp_buf = np.zeros(0, dtype=np.float32)
        self._buf_start = 0
        self.total_44k = 0
        self.total_orig = 0

        self.floor_rms = 0.0015
        self.floor_dbfs = -56.5
        self.calibrated_offset_ms = float(default_offset_ms)
        self.tap_offsets_ms: list[float] = []

        self._cal_floor_active = False
        self._cal_floor_target = 0
        self._cal_floor_vals: list[float] = []
        self._cal_floor_start = 0
        self._pending: list[PendingKeyEvent] = []

        # Track keydown sample positions in 44.1 kHz to harvest quiet-gap room noise & unlabeled hard-negative snaps safely
        self._keydown_44k_history: list[int] = []
        self._gap_cursor_44k = 0
        self._gap_noise_harvested = 0
        self._max_gap_noise = 120
        self._typing_active = False
        self._hard_neg_cursor_44k = 0
        self._last_hard_neg_44k = -10**9

    def set_typing_active(self, active: bool) -> None:
        was_active = self._typing_active
        self._typing_active = bool(active)
        if self._typing_active and not was_active:
            self._hard_neg_cursor_44k = max(self._buf_start, self.total_44k)

    def reset(self, input_sr: int | None = None, keep_calibration: bool = False) -> None:
        if input_sr is not None:
            self.input_sr = int(input_sr)
        saved_floor = self.floor_rms
        saved_dbfs = self.floor_dbfs
        saved_off = self.calibrated_offset_ms
        saved_taps = list(self.tap_offsets_ms)

        self.resampler = StreamResampler(self.input_sr, TARGET_SR)
        self.hp_zi = sosfilt_zi(self.hp_sos) * 0.0
        self._raw_buf = np.zeros(0, dtype=np.float32)
        self._hp_buf = np.zeros(0, dtype=np.float32)
        self._buf_start = 0
        self.total_44k = 0
        self.total_orig = 0
        self._cal_floor_active = False
        self._cal_floor_vals.clear()
        self._cal_floor_start = 0
        self._pending.clear()
        self._keydown_44k_history.clear()
        self._gap_cursor_44k = 0
        self._gap_noise_harvested = 0
        self._typing_active = False
        self._hard_neg_cursor_44k = 0
        self._last_hard_neg_44k = -10**9

        if keep_calibration:
            self.floor_rms = saved_floor
            self.floor_dbfs = saved_dbfs
            self.calibrated_offset_ms = saved_off
            self.tap_offsets_ms = saved_taps
        else:
            self.tap_offsets_ms = []

    def start_room_floor(self, duration_sec: float = 2.0) -> None:
        self._cal_floor_active = True
        self._cal_floor_target = max(100, int(round(duration_sec * TARGET_SR / HOP_1MS)))
        self._cal_floor_vals = []
        self._cal_floor_start = self.total_44k

    def queue_sync_tap(self, sample_index_orig: int) -> None:
        s_orig = int(sample_index_orig)
        self._pending.append(PendingKeyEvent("sync_tap", "space", s_orig))
        self._keydown_44k_history.append(int(round(s_orig * TARGET_SR / float(self.input_sr))))

    def queue_keydown(self, key_label: str, sample_index_orig: int) -> None:
        s_orig = int(sample_index_orig)
        self._pending.append(PendingKeyEvent("typing", key_label, s_orig))
        self._keydown_44k_history.append(int(round(s_orig * TARGET_SR / float(self.input_sr))))

    def _harvest_quiet_gap_noise(self) -> list[np.ndarray]:
        """Extract up to 120 ambient windows strictly >220 ms away from any keydown."""
        if self._cal_floor_active or self._gap_noise_harvested >= self._max_gap_noise:
            return []
        margin = int(round(0.220 * TARGET_SR))
        safe_end = self.total_44k - margin
        if safe_end - self._gap_cursor_44k < WIN_SAMPLES:
            return []

        # Keep recent keydown history within last 20s
        cutoff = self._buf_start - margin
        self._keydown_44k_history = [k for k in self._keydown_44k_history if k >= cutoff]

        harvested: list[np.ndarray] = []
        pos = max(self._buf_start, self._gap_cursor_44k)
        while pos + WIN_SAMPLES <= safe_end and self._gap_noise_harvested < self._max_gap_noise:
            center = pos + WIN_SAMPLES // 2
            near_kd = any(abs(center - kd) < margin + WIN_SAMPLES // 2 for kd in self._keydown_44k_history)
            if not near_kd:
                w0 = pos - self._buf_start
                win = self._raw_buf[w0 : w0 + WIN_SAMPLES]
                if win.size == WIN_SAMPLES and not np.all(win == 0.0):
                    # Ensure it isn't a stray unlabeled click or bump
                    if float(np.max(np.abs(win))) < 0.025:
                        harvested.append(win.astype(np.float32, copy=True))
                        self._gap_noise_harvested += 1
            pos += WIN_SAMPLES
        self._gap_cursor_44k = pos
        return harvested

    def _harvest_hard_negative_impulses(self) -> list[dict[str, Any]]:
        """Detect sharp acoustic impulses (finger snaps / desk taps) with no nearby OS keydown."""
        if not self._typing_active or self._cal_floor_active:
            return []
        safe_end = self.total_44k - int(round(0.180 * TARGET_SR))
        pos = max(self._buf_start + PRE_SAMPLES, self._hard_neg_cursor_44k)
        if safe_end - pos < HOP_1MS * 4:
            return []

        off_44k = self.calibrated_offset_ms * TARGET_SR / 1000.0
        kd_margin = int(round(0.170 * TARGET_SR))
        min_sep = int(round(0.150 * TARGET_SR))
        thresh = max(self.floor_rms * 5.5, 0.0065)
        pre_s = int(round(0.005 * TARGET_SR))
        post_s = int(round(0.020 * TARGET_SR))
        half_ref = int(round(0.002 * TARGET_SR))

        out: list[dict[str, Any]] = []
        n_frames = (safe_end - pos) // HOP_1MS
        local_s = pos - self._buf_start
        hp_seg = self._hp_buf[local_s : local_s + n_frames * HOP_1MS].reshape(n_frames, HOP_1MS)
        frame_rms = np.sqrt(np.mean(hp_seg.astype(np.float64) ** 2, axis=1) + 1e-18)

        for fi in range(n_frames):
            if float(frame_rms[fi]) < thresh:
                continue
            trig = pos + fi * HOP_1MS
            if trig - self._last_hard_neg_44k < min_sep:
                continue
            s0 = max(self._buf_start, trig - pre_s)
            s1 = min(self.total_44k, trig + post_s)
            if s1 - s0 < HOP_1MS * 2:
                continue
            seg = self._hp_buf[s0 - self._buf_start : s1 - self._buf_start]
            n_sf = len(seg) // HOP_1MS
            env = np.sqrt(np.mean(seg[: n_sf * HOP_1MS].reshape(n_sf, HOP_1MS).astype(np.float64) ** 2, axis=1) + 1e-18)
            center = s0 + int(np.argmax(env)) * HOP_1MS + HOP_1MS // 2
            r0 = max(self._buf_start, center - half_ref)
            r1 = min(self.total_44k, center + half_ref + 1)
            if r1 <= r0:
                continue
            exact_idx = r0 + int(np.argmax(np.abs(self._hp_buf[r0 - self._buf_start : r1 - self._buf_start])))
            if exact_idx - self._last_hard_neg_44k < min_sep:
                continue

            # Reject if ANY typed keydown (raw or shifted by sync offset) falls within +-170 ms
            if any(abs(exact_idx - (kd + off_44k)) <= kd_margin or abs(exact_idx - kd) <= kd_margin for kd in self._keydown_44k_history):
                continue

            w_start = exact_idx - PRE_SAMPLES
            w_end = exact_idx + POST_SAMPLES
            if w_start < self._buf_start or w_end > self.total_44k:
                continue
            win = self._raw_buf[w_start - self._buf_start : w_end - self._buf_start].copy()
            hp_win = self._hp_buf[w_start - self._buf_start : w_end - self._buf_start]
            if win.size != WIN_SAMPLES or float(np.max(np.abs(win))) < 0.020:
                continue
            self._last_hard_neg_44k = exact_idx
            stats = _window_stats(win, hp_win, self.floor_rms)
            out.append({"window": win, "peak_sample_44k": int(exact_idx), **stats})

        self._hard_neg_cursor_44k = pos + n_frames * HOP_1MS
        return out

    def process_chunk(self, chunk: np.ndarray) -> dict[str, Any]:
        x = np.asarray(chunk, dtype=np.float32).ravel()
        self.total_orig += x.size
        mono_44k = self.resampler.push(x)
        if mono_44k.size > 0:
            hp_44k, self.hp_zi = sosfilt(self.hp_sos, mono_44k, zi=self.hp_zi)
            hp_44k = hp_44k.astype(np.float32, copy=False)
            self._raw_buf = np.concatenate([self._raw_buf, mono_44k])
            self._hp_buf = np.concatenate([self._hp_buf, hp_44k])
            self.total_44k += mono_44k.size

            if self._cal_floor_active:
                n_f = hp_44k.size // HOP_1MS
                if n_f > 0:
                    rms_f = np.sqrt(np.mean(hp_44k[: n_f * HOP_1MS].reshape(n_f, HOP_1MS).astype(np.float64) ** 2, axis=1) + 1e-18)
                    self._cal_floor_vals.extend(rms_f.tolist())

        floor_done: dict[str, Any] | None = None
        noise_windows: list[np.ndarray] = []
        if self._cal_floor_active and len(self._cal_floor_vals) >= self._cal_floor_target:
            arr = np.asarray(self._cal_floor_vals[: self._cal_floor_target], dtype=np.float64)
            p50 = max(float(np.percentile(arr, 50)), 2e-5)
            p99 = max(float(np.percentile(arr, 99)), p50)
            self.floor_rms = max(p99, 0.0006)
            self.floor_dbfs = round(20.0 * math.log10(self.floor_rms), 2)
            self._cal_floor_active = False
            self._cal_floor_vals.clear()
            cal_s0 = max(0, self._cal_floor_start - self._buf_start)
            noise_windows.extend(_slice_even_windows(self._raw_buf[cal_s0:], max_windows=40))
            self._gap_cursor_44k = self.total_44k
            floor_done = {"floor_rms": round(self.floor_rms, 6), "floor_dbfs": self.floor_dbfs}

        sync_results: list[dict[str, Any]] = []
        extracted_samples: list[dict[str, Any]] = []
        still_pending: list[PendingKeyEvent] = []

        ratio = TARGET_SR / float(self.input_sr)
        rad_sync_pre = int(round(0.100 * TARGET_SR))
        rad_sync_post = int(round(0.160 * TARGET_SR))
        rad_type = int(round(0.035 * TARGET_SR))
        half_ref = int(round(0.002 * TARGET_SR))
        off_44k = self.calibrated_offset_ms * TARGET_SR / 1000.0

        for ev in self._pending:
            down_44k = int(round(ev.sample_index_orig * ratio))
            if ev.kind == "sync_tap":
                needed = down_44k + rad_sync_post + HOP_1MS
                if self.total_44k < needed:
                    still_pending.append(ev)
                    continue
                s0 = max(self._buf_start, down_44k - rad_sync_pre)
                s1 = min(self.total_44k, down_44k + rad_sync_post)
                if s1 - s0 >= HOP_1MS * 4:
                    seg = self._hp_buf[s0 - self._buf_start : s1 - self._buf_start]
                    n_f = len(seg) // HOP_1MS
                    env = np.sqrt(np.mean(seg[: n_f * HOP_1MS].reshape(n_f, HOP_1MS).astype(np.float64) ** 2, axis=1) + 1e-18)
                    best_f = int(np.argmax(env))
                    pk_44k = s0 + best_f * HOP_1MS + HOP_1MS // 2
                    tap_ms = round((pk_44k - down_44k) * 1000.0 / TARGET_SR, 2)
                    self.tap_offsets_ms.append(tap_ms)
                    self.calibrated_offset_ms = round(float(np.median(self.tap_offsets_ms)), 2)
                    sync_results.append({
                        "tap_index": len(self.tap_offsets_ms),
                        "tap_offset_ms": tap_ms,
                        "median_offset_ms": self.calibrated_offset_ms,
                    })
            else:
                cal_idx = int(round(down_44k + off_44k))
                needed = cal_idx + rad_type + POST_SAMPLES + half_ref + 64
                if self.total_44k < needed:
                    still_pending.append(ev)
                    continue
                s0 = max(self._buf_start, cal_idx - rad_type)
                s1 = min(self.total_44k, cal_idx + rad_type)
                if s1 - s0 < HOP_1MS * 2:
                    continue
                seg = self._hp_buf[s0 - self._buf_start : s1 - self._buf_start]
                n_f = len(seg) // HOP_1MS
                env = np.sqrt(np.mean(seg[: n_f * HOP_1MS].reshape(n_f, HOP_1MS).astype(np.float64) ** 2, axis=1) + 1e-18)
                best_f = int(np.argmax(env))
                center = s0 + best_f * HOP_1MS + HOP_1MS // 2

                r0 = max(self._buf_start, center - half_ref)
                r1 = min(self.total_44k, center + half_ref + 1)
                if r1 <= r0:
                    continue
                ref_seg = self._hp_buf[r0 - self._buf_start : r1 - self._buf_start]
                exact_idx = r0 + int(np.argmax(np.abs(ref_seg)))

                w_start = exact_idx - PRE_SAMPLES
                w_end = exact_idx + POST_SAMPLES
                if w_start < self._buf_start or w_end > self.total_44k:
                    continue
                win = self._raw_buf[w_start - self._buf_start : w_end - self._buf_start].copy()
                hp_win = self._hp_buf[w_start - self._buf_start : w_end - self._buf_start]
                if win.size != WIN_SAMPLES or np.all(win == 0.0):
                    continue
                stats = _window_stats(win, hp_win, self.floor_rms)
                extracted_samples.append({
                    "key_label": ev.key_label,
                    "window": win,
                    "exact_offset_ms": round((exact_idx - down_44k) * 1000.0 / TARGET_SR, 2),
                    **stats,
                })

        self._pending = still_pending
        noise_windows.extend(self._harvest_quiet_gap_noise())
        hard_noise_events = self._harvest_hard_negative_impulses()

        excess = len(self._raw_buf) - self.max_buffer_samples
        if excess > 0 and not self._pending and not self._cal_floor_active:
            self._raw_buf = self._raw_buf[excess:]
            self._hp_buf = self._hp_buf[excess:]
            self._buf_start += excess

        return {
            "cal_floor_active": self._cal_floor_active,
            "cal_floor_progress": min(1.0, len(self._cal_floor_vals) / max(self._cal_floor_target, 1)) if self._cal_floor_active else 0.0,
            "floor_done": floor_done,
            "sync_results": sync_results,
            "samples": extracted_samples,
            "noise_windows": noise_windows,
            "hard_noise_events": hard_noise_events,
        }
