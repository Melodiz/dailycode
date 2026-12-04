# Live Acoustic Keystroke Cockpit (`tools/demo/`)

100% offline, single-screen (`100vh`) live keyboard acoustic signal representation and audio-to-keystroke classification cockpit for the **AIE 3005** poster presentation on Apple Silicon (MacBook Air M2).

Runs entirely on real built-in microphone audio (`48 kHz` raw DSP-off capture resampled to `44.1 kHz`), real PyTorch `SupCon CQT-120 Full-FT` weights (`stage3 + stage4 + head + head_w`, `15.55 ms` median inference on Apple M2 `mps`), vectorized word-by-word acoustic dictionary decoding (`WordAcousticDecoder`) plus full-sentence `REPLAY` beam search, a hero **27-key Keyboard Probability Activation Map** (darker = higher probability `p`), live DAgger (`stage4 + head + head_w`) online calibration, and live vectorized `IncrementalTSNE` (`256d -> 2d`) embedding projections (`46.8 ms` per 20-step manifold update at `N=324`).

---

## 1. Quick Launch

```bash
./tools/demo/run.sh
```

Defaults to `http://127.0.0.1:8050/` and opens your browser automatically. Pass a custom port if needed (`./tools/demo/run.sh 8060`) or `DEMO_NO_OPEN=1 ./tools/demo/run.sh` to skip auto-opening the browser.

### One-Time Runtime Assets (Gitignored)

The demo uses local assets under gitignored `datasets/` and `checkpoints/`:
- `datasets/processed/target_m2_air_v1/` & `datasets/processed/episodes_v1.json`
- `checkpoints/phase4/ablation_front_cqt/checkpoint.pt` (base `SupCon CQT-120` encoder)
- `checkpoints/demo_profiles/m2_air_base/` (**read-only** cached multi-session `m2_air_support` + `nov28`/`nov29` profile, `2,900` train samples + `217` pure room noise windows, `10 ep`: **`75.31%` Val Top-1 / `86.42%` Val Top-3**, `sep=0.1854`; across all 20 held-out Monkeytype prompts [`656` chars]: **`90.85%` char Top-1**, Raw `9.15% CER / 40.71% WER` -> Char 3-gram `4.73% CER / 19.29% WER` -> Dict LM **`3.51% CER / 9.29% WER`**)
- `checkpoints/demo_profiles/m2_air_room_nov28/` and `checkpoints/demo_profiles/m2_air_room_nov29_backup/` (preserved room calibration backups)
- Per-profile diagnostic event logs (`checkpoints/demo_profiles/<profile>/live_events.jsonl`, inspectable via `GET /api/logs/live?limit=50`)

Optional: if `datasets/processed/target_mbp_pro_v1/` (`table` and `pillow` transcripts) is present locally, the `REPLAY` dataset selector detects it automatically.

---

## 2. Live DAgger Room Calibration Workflow

1. Open **`CALIBRATE ROOM`** and click **`⚡ Start DAgger (Auto Room Profile)`** on protected `m2_air_base` (automatically creates `dagger_HHMM_SS` warm-started from `m2_air_base` so sparse clicks keep base generalization) — or click **`+ New`** / **`+ Named Profile`** for manual naming.
2. Calibration capture enables raw `48 kHz` mic with `echoCancellation / noiseSuppression / autoGainControl` all off:
   - **Step 1 (2 s):** Keep hands off the keyboard to measure the room noise floor and harvest clean ambient room noise windows.
   - **Step 2 (5× Space):** Tap `Space` 5 times (~0.8 s pauses) to measure the OS keydown-to-audio latency offset.
   - **Step 3 (Free DAgger Live Typing):** Type any English words + `Space` freely (all valid `a–z` and `Space` keys accepted unconditionally; optional prompt hints are also shown):
     - **Predict FIRST (`record_dagger_sample`):** Before updating anything, the current model predicts Top-1 (`pred_top1`), logs whether it got your keypress right or wrong (`YOU TYPED` vs `GUESSED` green/red row + 4 KPI chips: `LIVE KEY ACC (30)`, `MISTAKES LEARNED (4×)`, `SNAPS LEARNED (5×)`, `UPDATES`), peak-aligns the audio (`[-15, +85 ms]`), saves it to `room_samples.npz`, and caches its `stage3` tensor.
     - **Automatic Hard-Negative Snap Harvesting (`CalibrationAudioBuffer._harvest_hard_negative_impulses`):** Sharp transient impulses (finger snaps, desk taps) occurring `>170 ms` away from any OS keydown are automatically harvested into `room_hard_noise.npz` (`record_dagger_hard_noise`) and trained as 28th `"noise"` class with **`5.0×`** weight.
     - **Cached-`stage3` DAgger gradient updates (`dagger_update_and_reembed`):** On every `Space`, snap event, or every 4 keystrokes, runs lightweight `AdamW` steps over `stage4 + head + head_w` (~`471 ms` warm including `IncrementalTSNE`), upweighting live mistakes **`4.0×`**, hard-negative snaps **`5.0×`**, recent clicks `2.2×`, random room replay `1.5×`, and `324` balanced `m2_air_base` anchors `0.8×`.
3. Click **`💾 Save & Test Live`** (or `Stop Capture` -> `⚡ Full Overfit (12 ep)`) to flush `full_model.pt`, `room_hard_noise.npz`, and `tsne_state.npz` and jump straight into **`LIVE DECODE`**.

---

## 3. Poster Presentation Modes & Silence / Noise Gate

- **`LIVE DECODE` (100% pure-audio word-by-word decoding + optional `⚡ Live DAgger` background fitting):**
  - Click **`Enable Mic`** (runs automatic `1.5 s` room floor calibration, builds a zero-training L2-normalized ambient floor embedding prototype `floor_sim`, and arms the detector; **`⏸ Pause`** / **`▶ Arm`** disarms without closing mic).
  - **Word-by-Word Decoder (`WordAcousticDecoder`):** Decodes one word at a time across `1..14`-letter words with top-3 probability chips, rebound-drop tolerance (`<0.40` weakest click drop), and duplicate-click collapse (e.g. `'tiime' -> 'time'`). Acoustic `Space` (`>= 2` letters) or a **`1.15 s` pause** commits the word cleanly as a pill under `COMMITTED` (`↵ Commit` forces commit, `⌫ Undo` removes accidental clicks/words). Verified across all **140 held-out Monkeytype words**: **`128/140` (`91.4%`) Word Top-1**, **`8.57%` WER**, **`138/140` (`98.6%`) Top-3**.
  - **Companion `⚡ Live DAgger: ON / OFF` in `LIVE DECODE`:** Clicking `⚡ Live DAgger: OFF` (auto-creating `dagger_HHMM_SS` if on protected `m2_air_base`, or turning `ON` automatically on any DAgger room profile) attaches the same `CalibrationAudioBuffer` keydown + hard-negative snap pipeline directly inside `LIVE DECODE`. OS keydowns (`a–z + Space`, `live_keydown`) and unlabeled snaps (`>170 ms` from any keydown) feed `record_dagger_sample` / `record_dagger_hard_noise` and run background `dagger_update_and_reembed` updates + weight saves, while live word predictions remain `100%` pure audio. Click the last committed word pill on any DAgger profile to correct it manually (`correct_last_word`).
  - **Tightened 3-layer non-keystroke rejection gate (`6.0×` default onset):** `500 Hz` HPF + `2–16 kHz` click-band BPF, 2-stage peak alignment matching training, **`68 ms`** refractory lock for fast two-hand rollover paired with weak `fast_rebound` rejection, 6-check physical impulse validator, plus 28th `"noise"` class (`noise_prob >= 0.42` argmax reject) & live `floor_sim` cosine rejector.
  - **Verified:** **`0` false keystrokes** across a `25 s` stream of `-47 dBFS` room noise, `-35 dBFS` speech-like bursts, and silence (`95` physical rejections + `30/30` neural noise rejections), **`0` false keystrokes** on recorded `room_noise.npz` ambient floor audio, and **`34/35` (`97.1%`)** recall on `48 kHz` Prompt 1 audio.
  - Toggle **`Blind Audio-Only`** (`WORDS`, `KEY CONF`, `NOISE BLK`) vs **`Guided Prompt`** (`WORD ACC`, `WER`, `KEY CONF`).
- **Hero Keyboard Probability Activation Map:** Full-size 27-key QWERTY activation heatmap where **darker shading = higher `p(key | audio)`** across all 27 keys, plus `#1/#2/#3` badges and clickable recent-click history pills along the bottom strip.
- **`REPLAY`:** Plays any real Monkeytype prompt with reconstructed `44.1 kHz` WAV audio (`1.0×` or `0.5×` speed), `0–22 kHz` spectrogram (`8 kHz` SSL Nyquist line), full 27-key probability activation map, LM switcher (**`Dict LM`** <-> **`Char 3g`**), and live 2D embedding trajectory vectors.
- **`▶ Replay Fit`:** Replays recorded `IncrementalTSNE` cluster condensation animations on fitted profiles.

---

## 4. Verification

```bash
# Fast non-training runtime check (<20s, no laptop lag)
/opt/homebrew/anaconda3/bin/python3 tools/demo/verify_demo.py

# Include local multi-epoch overfit smoke checks (runs training on MPS)
/opt/homebrew/anaconda3/bin/python3 tools/demo/verify_demo.py --with-train
```

Verifies:
1. Cached multi-session `m2_air_base` load on `mps` (`75.31%` Val Top-1 / `86.42%` Top-3, `sep=0.1854`).
2. Single-keystroke MPS latency (`23.58 ms` median in quick run, `<25 ms` gate) and 27-key `probs_27` sum check.
3. All 20 `m2_air_monkeytype` prompts (`90.85%` char Top-1, **`9.29%` Dict-LM WER / `3.51%` CER**) + `StreamingBeamTracer.undo_last()`, plus **Check 3b** `WordAcousticDecoder` across all 140 held-out words (**`91.4%` Top-1 / `8.57%` WER / `98.6%` Top-3**), `'tiime' -> 'time'` collapse, and `undo_last()`.
4. 3-layer silence/noise/speech rejection gate (`0` false keystrokes on `25 s` room+speech+silence stream, `30/30` synthetic noise/speech neural rejections, `0` false keystrokes on clean `room_noise.npz` floor audio, **`34/35` `97.1%`** real Prompt 1 `48 kHz` recall), floor noise harvesting (`29` windows), and `CalibrationAudioBuffer` hard-negative snap harvesting (`1` unlabeled impulse harvested).
5. `m2_air_base` read-only protection, `IncrementalTSNE` speed (`79.5 ms` at `N=324`), and cached-`stage3` DAgger 1-step + `record_dagger_hard_noise` + t-SNE update check (`470.7 ms` warm, finite weights, `full_model.pt` and `room_hard_noise.npz` saved cleanly).
