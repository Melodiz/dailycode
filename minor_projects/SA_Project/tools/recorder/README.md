# Keystroke Acoustic Recorder

Interactive, 100% client-side browser typing and raw microphone recorder for collecting session-disjoint `support` and `query` takes on held-out laptops (**MacBook Air** and **MacBook Pro**, built-in mic). It runs with zero external dependencies or build steps.

## Run locally or over static HTTPS

**Recommended (one-shot Guided 3-Take Suite: Support → Query → Monkeytype):**

```sh
./tools/recorder/run.sh --suite m2_air
```

Or run a single manual take:

```sh
./tools/recorder/run.sh
```

Or pass a custom port, e.g. `./tools/recorder/run.sh 8080` or `./tools/recorder/run.sh --suite m2_air 8080`.

Alternatively, from the repository root, start Python's static server manually and open [http://localhost:8000/tools/recorder/](http://localhost:8000/tools/recorder/):

```sh
python3 -m http.server 8000 --bind 127.0.0.1
```

> Microphone permissions, raw `AudioWorklet` capture, and ES modules require a Secure Context (`http://localhost` or `https://`). Opening `index.html` directly via `file://` is blocked. For static HTTPS hosting, copy the `tools/recorder/` directory as-is and ensure `.js` files are served with a JavaScript MIME type.

## Session workflow

1. **Setup:** Enter `device_id` (e.g., `mba_m2`, `mbp_14`), `session_type` (`support` / `query` / `pilot`), `mode` (`36-key`, `letters`, or `digits`), target per-key quota (`Support 25`, `Query 15`, `Quick test 5`, or custom), and optional `room_note`.
2. **Microphone & DSP check:** Click **Enable microphone** and select the built-in input by label. Confirm the DSP status badges show `off` for `echoCancellation`, `noiseSuppression`, and `autoGainControl`, and sample rate is `>= 32 kHz` (48 kHz requested).
3. **Pre-recording calibration (same continuous WAV):**
   - **Room silence baseline (3 s):** Hands off the laptop to capture the ambient noise floor.
   - **Latency sync calibration:** Tap `Space` 5 times with ~1 second pauses so offline scripts can measure the device's `audio_onset - keydown_ts` offset.
4. **Adaptive natural typing:** Type the natural English words and numeric groups at a comfortable pace (no WPM speed-race timer). The adaptive generator prioritizes under-quota keys while avoiding sequential single-key repeats. A live QWERTY + number-row heatmap tracks per-key coverage. Use **Pause typing** to rest without splitting the WAV (pause intervals are logged).
5. **Review & export:** Inspect duration, clipping count, per-key `min / median / max`, and clean non-overlapping keystroke percentage (`gap >= 150 ms`). Download `session_<device_id>_<session_type>_<mode>_<YYYYMMDD_HHMMSS>.zip` containing `audio.wav` and `events.json` (or individual fallback files). Never commit raw recordings to Git (`.gitignore` excludes `*.wav`, `*.zip`, `events.json`, and `session_*/`).

## Output format (`schema_version: "1.0"`)

- **`audio.wav`:** Continuous mono signed 16-bit little-endian PCM at `audioContext.sampleRate` (requested 48 kHz).
- **`events.json`:**
  - `session`: `session_id`, `device_id`, `session_type`, `mode`, `quota_per_key`, `room_note`, `started_iso`, `ended_iso`, `user_agent`.
  - `audio`: `sample_rate`, `channels`, `bit_depth`, `total_samples`, `duration_sec`, `clip_count`, `track_label`, `track_settings`, `interruption`.
  - `calibration`: `room_silence` (`start_perf_ms`, `end_perf_ms`, `start_sample`, `end_sample`, `start_audio_sec`, `end_audio_sec`) and `sync_taps_target` / `sync_taps_completed`.
  - `clock_sync_anchors`: periodic `{ sample_index, perf_ms }` pairs emitted from [recorder-worklet.js](recorder-worklet.js) and interpolated by [metrics.js](metrics.js) to eliminate clock drift.
  - `pauses`: `[start_sample, end_sample, start_perf_ms, end_perf_ms, start_audio_sec, end_audio_sec]`.
  - `prompts`: generated prompt strings (`prompt_id`, `text`, `kind`).
  - `events`: all non-repeat `keydown` and `keyup` events across calibration and typing with physical `event.code`, `key`, `perf_ms`, interpolated `sample_index`, `audio_time_sec`, `expected_code`, `actual_code`, `matched`, `prompt_id`, `char_index`, and `prev_keydown_gap_ms`.
  - `summary`: `target_keys_count`, `keys_at_quota`, `min_key_count`, `median_key_count`, `max_key_count`, `total_typing_keydowns`, `matched_typing_keydowns`, `sync_taps_recorded`, `clean_gap_150ms_pct`, and `counts_by_key`.

## Verification

- Automated checks verified JS syntax (`node --check`), 36-key coverage and quota convergence in [wordlists.js](wordlists.js), timeline interpolation and overlap diagnostics in [metrics.js](metrics.js), WAV + CRC32/STORE ZIP generation in [wav-zip.js](wav-zip.js) via Python `zipfile` and `wave`, and zero external runtime URLs.
- Target-laptop browser validation (actual MacBook Air / MacBook Pro built-in mic `track.getSettings()` + audible sync-tap alignment check) is pending live hardware capture.
