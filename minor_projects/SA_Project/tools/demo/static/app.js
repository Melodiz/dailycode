import { LETTERS, MONKEYTYPE_WORDS, WORD_BANK, charToCode, codeToChar } from '/wordlists.js';
import { MicCapture, SignalScope } from './audio-capture.js?v=dagger5';
import { EmbeddingViz } from './embed-viz.js?v=dagger5';
import { KeyboardActivationViz } from './keyboard-viz.js?v=dagger5';

const el = id => document.getElementById(id);

const QWERTY_ROWS = [
  ['q', 'w', 'e', 'r', 't', 'y', 'u', 'i', 'o', 'p'],
  ['a', 's', 'd', 'f', 'g', 'h', 'j', 'k', 'l'],
  ['z', 'x', 'c', 'v', 'b', 'n', 'm'],
];

const ALL_27 = [...LETTERS, 'space'];

const app = {
  mode: 'live',          // 'live' | 'calibrate' | 'replay'
  liveSubmode: 'blind',  // 'blind' | 'guided'
  lmMode: 'dict_lm',     // 'dict_lm' | 'char_3gram'
  status: null,
  activeProfile: 'm2_air_base',
  activeMeta: null,
  latencies: [],
  guidedPrompt: '',

  // Audio & viz instances
  mic: new MicCapture(),
  scope: null,
  kbdViz: null,
  embedViz: null,
  liveSteps: [],

  // Live WS state
  liveWs: null,
  calWs: null,
  liveArmed: false,
  liveFloorCalibrated: false,

  // Replay state
  replayDatasets: [],
  replayData: null,
  replayAudioCtx: null,
  replayAudioBuf: null,
  replaySource: null,
  replayAnalyser: null,
  replayPlaying: false,
  replaySpeed: 1.0,
  replayStepIdx: -1,
  replayStartPerf: 0,
  replayOffsetSec: 0,
  replayRaf: 0,

  // Calibration room & DAgger state
  calPhase: 'idle', // 'idle' | 'floor' | 'sync' | 'typing' | 'adapting'
  calSyncCount: 0,
  calSyncReadyAt: 0,
  calPromptText: '',
  calCursor: 0,
  calTyped: [],
  calRecentWords: [],
  calCounts: Object.fromEntries(ALL_27.map(k => [k, 0])),
  calPerKeyAcc: {},
  calKeyListenerAttached: false,
  daggerExpertChars: [],
  daggerGuessItems: [],
  // Word-by-word LIVE DECODE state
  guidedWord: '',
  liveWordCommitted: [],
  liveWordStats: null,
  liveCurWord: { raw_word: '', best_word: '', top3_words: [] },
  liveDaggerEnabled: false,
  liveKeyListenerAttached: false,
  liveConfWindow: [],
  noiseBlockedCount: 0,
};

function wsUrl(path) {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${location.host}${path}`;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

// ---------------------------------------------------------------------------
// QWERTY Keyboard Builder & Updaters
// ---------------------------------------------------------------------------

function clearQwertyTop3() {
  if (!app.kbdViz || app.mode === 'calibrate') return;
  app.kbdViz.clear();
}

function renderQwertyTop3(msgOrTop3) {
  if (!app.kbdViz || app.mode === 'calibrate') return;
  if (Array.isArray(msgOrTop3)) {
    app.kbdViz.renderProbabilities(null, msgOrTop3, {});
  } else if (msgOrTop3 && typeof msgOrTop3 === 'object') {
    app.kbdViz.renderProbabilities(msgOrTop3.probs_27, msgOrTop3.top3_acoustic, { noiseProb: msgOrTop3.noise_prob });
  }
}

function renderQwertyCalibrationHeatmap(flashKey = null) {
  if (!app.kbdViz || app.mode !== 'calibrate') return;
  app.kbdViz.renderCalibrationHeatmap(app.calCounts || {}, app.calPerKeyAcc || {}, flashKey);
}

// ---------------------------------------------------------------------------
// Decoded Text Readout & Live CER / WER
// ---------------------------------------------------------------------------

function renderDecodedReadout({ target = '', raw = '', beam = '', metricsRaw = null, metricsBeam = null }) {
  const showTarget = Boolean(target);
  el('lane-target').hidden = !showTarget;
  if (showTarget) {
    el('txt-target').textContent = target;
  }

  // Raw Argmax with coral mismatch highlights when target is known
  const rawEl = el('txt-raw');
  if (!raw) {
    rawEl.innerHTML = '<span class="placeholder">Waiting for acoustic keystrokes…</span>';
  } else if (showTarget) {
    let html = '';
    for (let i = 0; i < raw.length; i++) {
      const ch = raw[i];
      const disp = ch === ' ' ? '&nbsp;' : escapeHtml(ch);
      const ok = i < target.length && ch === target[i];
      html += ok ? `<span class="ch-ok">${disp}</span>` : `<span class="ch-err">${disp}</span>`;
    }
    rawEl.innerHTML = html;
  } else {
    rawEl.textContent = raw;
  }

  // Beam + LM lane
  const beamEl = el('txt-beam');
  if (!beam) {
    beamEl.innerHTML = '<span class="placeholder">Decoded text appears live here…</span>';
  } else if (showTarget) {
    let html = '';
    for (let i = 0; i < beam.length; i++) {
      const ch = beam[i];
      const disp = ch === ' ' ? '&nbsp;' : escapeHtml(ch);
      const wrong = i < target.length && ch !== target[i];
      const fixedFromRaw = !wrong && i < raw.length && raw[i] !== ch;
      if (wrong) html += `<span class="ch-err">${disp}</span>`;
      else if (fixedFromRaw) html += `<span class="ch-fixed">${disp}</span>`;
      else html += disp;
    }
    beamEl.innerHTML = html;
  } else {
    beamEl.textContent = beam;
  }

  // Live CER / WER pills
  const showMetrics = Boolean(metricsRaw && metricsBeam);
  el('metric-pills').style.opacity = showMetrics ? '1' : '0.4';
  if (showMetrics) {
    el('val-cer-raw').textContent = `${(metricsRaw.cer * 100).toFixed(1)}%`;
    el('val-cer-beam').textContent = `${(metricsBeam.cer * 100).toFixed(1)}%`;
    el('val-wer-beam').textContent = `${(metricsBeam.wer * 100).toFixed(1)}%`;
  } else {
    el('val-cer-raw').textContent = '—';
    el('val-cer-beam').textContent = '—';
    el('val-wer-beam').textContent = '—';
  }
}

function generateGuidedWord() {
  const pool = WORD_BANK.length ? WORD_BANK : MONKEYTYPE_WORDS;
  let w = pool[Math.floor(Math.random() * pool.length)];
  if (w === app.guidedWord && pool.length > 1) {
    w = pool[Math.floor(Math.random() * pool.length)];
  }
  return String(w || 'water').toLowerCase();
}

function renderLiveWordReadout() {
  const showTarget = app.liveSubmode === 'guided' && Boolean(app.guidedWord);
  el('wlane-target').hidden = !showTarget;
  if (showTarget) {
    el('txt-word-target').textContent = app.guidedWord;
  }

  const rawW = app.liveCurWord?.raw_word || '';
  const bestW = app.liveCurWord?.best_word || '';
  const top3W = app.liveCurWord?.top3_words || [];

  const rawEl = el('txt-word-raw');
  if (!rawW) {
    rawEl.innerHTML = '<span class="placeholder">type word + Space…</span>';
    el('txt-word-best').textContent = '—';
  } else {
    rawEl.textContent = rawW;
    el('txt-word-best').textContent = bestW || rawW;
  }

  const chipsRoot = el('word-top3-chips');
  chipsRoot.replaceChildren();
  top3W.slice(0, 3).forEach((cand, idx) => {
    const sp = document.createElement('span');
    sp.className = idx === 0 ? 'wchip w1' : 'wchip';
    sp.textContent = `#${idx + 1} ${cand.word} ${Math.round((cand.prob || 0) * 100)}%`;
    chipsRoot.appendChild(sp);
  });

  const strip = el('word-committed-strip');
  if (!app.liveWordCommitted.length) {
    strip.innerHTML = '<span class="placeholder">Spacebar or 1.15 s pause commits current word…</span>';
  } else {
    const slice = app.liveWordCommitted.slice(-14);
    const pills = slice.map((item, idx) => {
      const sp = document.createElement('span');
      const ok = item.exact_match === true;
      const err = item.exact_match === false;
      const isLast = idx === slice.length - 1;
      const canCorrect = isLast && app.activeProfile !== 'm2_air_base' && (item.n_clicks || 0) > 0;
      sp.className = 'cw-pill' + (ok ? ' ok' : err ? ' err' : '') + (canCorrect ? ' clickable' : '');
      const prefix = ok ? '✓ ' : err ? '✗ ' : '';
      sp.textContent = prefix + (item.best_word || item.raw_word || '?');
      sp.title = canCorrect
        ? `Click to correct & teach DAgger (${item.n_clicks} clicks, raw: ${item.raw_word})`
        : item.target ? `Target: ${item.target} · Raw: ${item.raw_word}` : `Raw: ${item.raw_word}`;
      if (canCorrect) {
        sp.addEventListener('click', () => {
          const n = item.n_clicks || (item.raw_word || '').length;
          const ans = window.prompt(
            `Teach DAgger what you actually typed for the last word (${n} clicks, raw '${item.raw_word}'):`,
            item.target || item.best_word || '',
          );
          if (!ans) return;
          if (app.liveWs?.readyState === WebSocket.OPEN) {
            app.liveWs.send(JSON.stringify({ type: 'correct_last_word', target_word: ans.trim().toLowerCase() }));
          }
        });
      }
      return sp;
    });
    strip.replaceChildren(...pills);
    strip.scrollLeft = strip.scrollWidth;
  }

  const confAvg = app.liveConfWindow.length
    ? app.liveConfWindow.reduce((a, b) => a + b, 0) / app.liveConfWindow.length
    : null;
  const confStr = confAvg != null ? `${Math.round(confAvg * 100)}%` : '—';

  const st = app.liveWordStats;
  if (app.liveSubmode === 'guided') {
    el('lbl-word-acc').textContent = 'WORD ACC';
    el('lbl-word-wer').textContent = 'WER';
    el('lbl-live-extra').textContent = 'KEY CONF';
    if (st && st.n_guided > 0 && st.word_acc != null) {
      el('val-word-acc').textContent = `${st.n_correct}/${st.n_guided} (${(st.word_acc * 100).toFixed(0)}%)`;
      el('val-word-wer').textContent = `${(st.wer * 100).toFixed(1)}%`;
    } else {
      el('val-word-acc').textContent = '0/0';
      el('val-word-wer').textContent = '—';
    }
    el('val-live-extra').textContent = confStr;
  } else {
    el('lbl-word-acc').textContent = 'WORDS';
    el('lbl-word-wer').textContent = 'KEY CONF';
    el('lbl-live-extra').textContent = 'NOISE BLK';
    el('val-word-acc').textContent = String(app.liveWordCommitted.length);
    el('val-word-wer').textContent = confStr;
    el('val-live-extra').textContent = String(app.noiseBlockedCount);
  }
}

// ---------------------------------------------------------------------------
// Adaptive Calibration Prompt Generator (prioritizes under-sampled & weak keys)
// ---------------------------------------------------------------------------

function generateAdaptiveCalibrationPrompt() {
  const counts = app.calCounts || {};
  const accs = app.calPerKeyAcc || {};
  const targetPerKey = 15;
  const deficit = {};
  for (const ch of LETTERS) {
    const c = counts[ch] || 0;
    const acc = typeof accs[ch] === 'number' ? accs[ch] : 0.7;
    // Higher weight for keys below 15 samples AND keys with lowest validation accuracy
    const sampleNeed = Math.max(0, targetPerKey - c) * 2.2;
    const accNeed = Math.max(0, 1.0 - acc) * 14.0;
    deficit[ch] = sampleNeed + accNeed + 0.5;
  }

  const exclude = new Set(app.calRecentWords.slice(-14));
  const chosen = [];
  for (let wi = 0; wi < 6; wi++) {
    let bestPool = WORD_BANK.filter(w => !exclude.has(w));
    if (!bestPool.length) bestPool = WORD_BANK;
    const scored = bestPool.map(word => {
      let s = 0;
      const seenInWord = new Set();
      for (const ch of word) {
        const bonus = seenInWord.has(ch) ? 0.45 : 1.0;
        seenInWord.add(ch);
        s += (deficit[ch] || 0) * bonus;
      }
      return { word, score: s / Math.pow(word.length, 0.35) };
    });
    scored.sort((a, b) => b.score - a.score);
    const pick = scored[Math.floor(Math.random() * Math.min(5, scored.length))].word;
    chosen.push(pick);
    exclude.add(pick);
    for (const ch of pick) deficit[ch] = Math.max(0.2, (deficit[ch] || 0) - 2.2);
  }
  app.calRecentWords = app.calRecentWords.concat(chosen).slice(-18);
  return chosen.join(' ');
}

// ---------------------------------------------------------------------------
// Telemetry & Profile Management
// ---------------------------------------------------------------------------

function updateTelemetry(meta) {
  if (!meta) return;
  app.activeMeta = meta;
  const baseLbl = meta.base_model || 'SupCon CQT-120';
  const modeLbl = meta.train_mode || '—';
  const shortMode = String(modeLbl).replace(/^full_overfit_/, '');
  if (el('tel-mode-line')) {
    el('tel-mode-line').textContent = `${baseLbl} · ${shortMode}`;
    el('tel-mode-line').title = `${baseLbl} · ${modeLbl}`;
  }

  const roomN = meta.room_sample_total || 0;
  const snapN = meta.room_hard_noise_total || 0;
  el('tel-room-n').textContent = `${roomN} keys · ${snapN} snaps`;

  const syncTxt = meta.sync_offset_ms != null ? `${Number(meta.sync_offset_ms).toFixed(1)} ms` : '53.0 ms';
  const flTxt = meta.room_floor_dbfs != null ? `${Number(meta.room_floor_dbfs).toFixed(0)} dB` : 'auto';
  el('tel-sync').textContent = `${syncTxt} / ${flTxt}`;

  const t1 = meta.val_top1 != null ? `${(meta.val_top1 * 100).toFixed(1)}%` : '—';
  const t3 = meta.val_top3 != null ? `${(meta.val_top3 * 100).toFixed(1)}%` : '—';
  el('tel-acc').textContent = `${t1} / ${t3}`;

  const dgAcc = meta.dagger_rolling_acc != null ? `${Math.round(meta.dagger_rolling_acc * 100)}% (30)` : '—';
  if (el('tel-dagger-acc')) el('tel-dagger-acc').textContent = dgAcc;

  const sepTxt = meta.cluster_sep != null ? Number(meta.cluster_sep).toFixed(3) : '—';
  if (el('tel-sep')) el('tel-sep').textContent = sepTxt;

  el('embed-val-acc').textContent = t1;
  el('embed-sep').textContent = sepTxt;

  if (meta.dagger_rolling_acc != null) {
    el('embed-room-chip').hidden = false;
    if (el('embed-room-lbl')) el('embed-room-lbl').textContent = 'DAGGER LIVE';
    el('embed-room-acc').textContent = `${Math.round(meta.dagger_rolling_acc * 100)}%`;
  } else if (meta.room_val_top1 != null && meta.room_val_n > 0) {
    el('embed-room-chip').hidden = false;
    if (el('embed-room-lbl')) el('embed-room-lbl').textContent = 'ROOM VAL';
    el('embed-room-acc').textContent = `${(meta.room_val_top1 * 100).toFixed(1)}% (n=${meta.room_val_n})`;
  } else {
    el('embed-room-chip').hidden = true;
  }

  if (el('dg-kpi-acc')) {
    el('dg-kpi-acc').textContent = meta.dagger_rolling_acc != null ? `${Math.round(meta.dagger_rolling_acc * 100)}%` : '—';
    el('dg-kpi-err').textContent = String(meta.dagger_errors_total ?? 0);
    el('dg-kpi-snap').textContent = String(snapN);
    el('dg-kpi-upd').textContent = `#${meta.dagger_updates ?? 0}`;
  }

  // Weakest keys readout
  const pka = meta.per_key_acc || {};
  app.calPerKeyAcc = pka;
  const entries = Object.entries(pka).sort((a, b) => a[1] - b[1]).slice(0, 6);
  el('tel-weak-keys').textContent = entries.length
    ? entries.map(([k, v]) => `${k === 'space' ? 'SPC' : k.toUpperCase()} ${Math.round(v * 100)}%`).join(' · ')
    : '—';

  if (meta.room_counts) {
    app.calCounts = { ...Object.fromEntries(ALL_27.map(k => [k, 0])), ...meta.room_counts };
    const minC = Math.min(...ALL_27.map(k => app.calCounts[k] || 0));
    const isBase = app.activeProfile === 'm2_air_base';
    el('btn-adapt-lora').disabled = isBase || roomN === 0 || app.calPhase === 'adapting';
    el('btn-cal-save-test').disabled = isBase || (roomN + snapN) === 0 || app.calPhase === 'adapting';
    el('cal-status-msg').textContent = isBase
      ? 'm2_air_base is protected — click "⚡ Start DAgger (Auto Room Profile)" to adapt live.'
      : `Room: ${roomN} keys (min ${minC}/key) · ${snapN} snaps · Sync ${syncTxt} · Floor ${flTxt}`;
    renderQwertyCalibrationHeatmap();
    if (app.mode === 'calibrate') updateCalReadOnlyUi();
  }
  if (app.mode === 'live') renderLiveWordReadout();
}

function recordLatency(ms) {
  if (typeof ms !== 'number') return;
  el('pill-latency').textContent = `${ms.toFixed(1)} ms`;
  app.latencies.push(ms);
  if (app.latencies.length > 40) app.latencies.shift();
  const avg = app.latencies.reduce((a, b) => a + b, 0) / app.latencies.length;
  el('tel-lat').textContent = `${avg.toFixed(1)} ms`;
}

async function fetchStatusAndInit() {
  const res = await fetch('/api/status');
  const data = await res.json();
  app.status = data;
  app.activeProfile = data.active_profile;
  app.replayDatasets = data.replay_datasets || [];

  el('tel-device-badge').textContent = String(data.device || 'cpu').toUpperCase();
  el('tel-device-badge').className = data.device === 'mps' ? 'micro-tag emerald' : 'micro-tag accent';

  populateProfileDropdown(data.profiles || [], data.active_profile);
  populateReplayDropdowns(app.replayDatasets);
  updateTelemetry(data.active_meta);
  await loadProfileEmbeddings(data.active_profile);

  // Preload default Replay prompt (#1 "left still old must now world until" if available)
  if (app.replayDatasets.length) {
    const ds = app.replayDatasets[0];
    const preferred = ds.prompts.find(p => p.prompt_id === 1) || ds.prompts[0];
    if (preferred) {
      el('replay-dataset').value = ds.id;
      populateReplayPrompts(ds.id, preferred.prompt_id);
    }
  }
  if (app.activeProfile !== 'm2_air_base') {
    app.liveDaggerEnabled = true;
  }
  syncLiveDaggerState();
}

function populateProfileDropdown(profiles, activeName) {
  const sel = el('profile-select');
  sel.replaceChildren();
  for (const p of profiles) {
    const nRoom = p.room_sample_total || 0;
    const lbl = nRoom > 0 ? `${p.name} (${nRoom} room)` : p.name;
    sel.appendChild(new Option(lbl, p.name));
  }
  sel.value = activeName;
}

async function loadProfileEmbeddings(profileName) {
  const res = await fetch(`/api/profiles/${encodeURIComponent(profileName)}/embeddings`);
  if (!res.ok) return;
  const payload = await res.json();
  app.embedViz.setPayload(payload);
  const trajLen = payload.trajectory?.length || 0;
  const maxIdx = Math.max(0, trajLen - 1);
  el('epoch-slider').max = String(maxIdx);
  el('epoch-slider').value = String(maxIdx);
  el('epoch-slider').disabled = trajLen <= 1;
  el('btn-watch-adapt').disabled = trajLen <= 1;
  el('btn-watch-adapt').textContent = trajLen > 1 ? `▶ Replay Fit (${trajLen})` : '▶ Replay Fit';
}

async function activateProfile(name) {
  const res = await fetch(`/api/profiles/${encodeURIComponent(name)}/activate`, { method: 'POST' });
  if (!res.ok) return;
  const data = await res.json();
  app.activeProfile = data.active_profile;
  app.daggerExpertChars = [];
  app.daggerGuessItems = [];
  app.liveDaggerEnabled = app.activeProfile !== 'm2_air_base';
  renderDaggerFeed();
  updateTelemetry(data.meta);
  await loadProfileEmbeddings(app.activeProfile);
  if (app.mode === 'replay') {
    await loadCurrentReplayPrompt(false);
  } else if (app.mode === 'live') {
    resetLivePhrase(true);
    syncLiveDaggerState();
  } else if (app.mode === 'calibrate') {
    openCalWs();
  }
}

async function createAndActivateAutoDaggerProfile() {
  const now = new Date();
  const hh = String(now.getHours()).padStart(2, '0');
  const mm = String(now.getMinutes()).padStart(2, '0');
  const ss = String(now.getSeconds()).padStart(2, '0');
  const name = `dagger_${hh}${mm}_${ss}`;
  const res = await fetch('/api/profiles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, init_mode: 'm2_air_base', clone_from: 'm2_air_base' }),
  });
  if (!res.ok) return null;
  const data = await res.json();
  populateProfileDropdown(data.profiles || [], data.active_profile);
  app.activeProfile = data.active_profile;
  updateTelemetry(data.meta);
  await loadProfileEmbeddings(data.active_profile);
  return data;
}

// ---------------------------------------------------------------------------
// Microphone & Pure-Audio Live Decode Mode
// ---------------------------------------------------------------------------

async function toggleMic() {
  if (app.mic.active) {
    closeLiveWs();
    closeCalWs();
    app.mic.disable();
    if (!app.replayPlaying) app.scope.detachAnalyser();
    updateMicUi();
    return;
  }
  try {
    const info = await app.mic.enable();
    app.scope.attachAnalyser(app.mic.analyser, info.sampleRate);
    el('signal-source-tag').textContent = `${(info.sampleRate / 1000).toFixed(1).replace(/\.0$/, '')} kHz ${info.dspOff ? 'RAW DSP-OFF' : 'DSP-ON WARN'}`;
    el('signal-source-tag').className = info.dspOff ? 'micro-tag emerald' : 'micro-tag';
    updateMicUi();

    if (app.mode === 'live') {
      openLiveWs();
    } else if (app.mode === 'calibrate') {
      openCalWs();
    }
  } catch (err) {
    el('mic-label').textContent = 'Mic Denied';
    console.error('Microphone error:', err);
  }
}

function updateMicUi() {
  const btn = el('btn-mic');
  const floorBtn = el('btn-floor');
  if (!app.mic.active) {
    btn.className = 'tb-btn mic-off';
    el('mic-label').textContent = 'Enable Mic';
    floorBtn.disabled = true;
    app.liveArmed = false;
    app.liveFloorCalibrated = false;
    updateLiveArmUi();
    if (!app.replayPlaying) {
      el('signal-source-tag').textContent = 'IDLE';
      el('signal-source-tag').className = 'micro-tag';
    }
    return;
  }
  const info = app.mic.getInfo();
  const khz = (info.sampleRate / 1000).toFixed(1).replace(/\.0$/, '');
  btn.className = info.dspOff ? 'tb-btn mic-on' : 'tb-btn mic-warn';
  el('mic-label').textContent = info.dspOff ? `${khz}k Raw` : `${khz}k DSP`;
  floorBtn.disabled = app.mode !== 'live';
  updateLiveArmUi();
}

function detachLiveKeyListener() {
  if (app.liveKeyListenerAttached) {
    window.removeEventListener('keydown', onLiveKeydown);
    app.liveKeyListenerAttached = false;
  }
}

function attachLiveKeyListener() {
  if (!app.liveKeyListenerAttached) {
    window.addEventListener('keydown', onLiveKeydown);
    app.liveKeyListenerAttached = true;
  }
}

function onLiveKeydown(event) {
  if (app.mode !== 'live' || !app.liveDaggerEnabled || !app.mic.active) return;
  if (app.activeProfile === 'm2_air_base') return;
  if (event.repeat || event.metaKey || event.ctrlKey || event.altKey) return;
  const tag = document.activeElement?.tagName;
  if (['INPUT', 'SELECT', 'TEXTAREA'].includes(tag)) return;

  if (event.code === 'Space') event.preventDefault();
  const actualChar = codeToChar(event.code);
  if (!actualChar) return;
  const keyLabel = actualChar === ' ' ? 'space' : actualChar;
  if (!ALL_27.includes(keyLabel)) return;

  const sampleIdx = app.mic.estimateSampleIndex(performance.now());
  if (app.liveWs?.readyState === WebSocket.OPEN) {
    app.liveWs.send(JSON.stringify({
      type: 'live_keydown',
      key_label: keyLabel,
      sample_index: sampleIdx,
    }));
  }
}

function syncLiveDaggerState() {
  const isBase = app.activeProfile === 'm2_air_base';
  if (isBase) app.liveDaggerEnabled = false;
  const active = Boolean(app.mode === 'live' && app.liveDaggerEnabled && !isBase);

  const btn = el('btn-live-dagger');
  if (btn) {
    btn.classList.toggle('active', active);
    btn.textContent = active ? '⚡ Live DAgger: ON' : '⚡ Live DAgger: OFF';
  }
  const badge = el('live-audio-badge');
  if (badge) {
    if (active) {
      badge.textContent = app.liveSubmode === 'guided' ? 'GUIDED + DAGGER' : 'LIVE DAGGER';
      badge.className = 'micro-tag accent';
    } else {
      badge.textContent = app.liveSubmode === 'guided' ? 'GUIDED WORD' : 'PURE AUDIO';
      badge.className = 'micro-tag emerald';
    }
  }

  if (active && app.mic.active) {
    attachLiveKeyListener();
  } else {
    detachLiveKeyListener();
  }

  if (app.liveWs?.readyState === WebSocket.OPEN) {
    app.liveWs.send(JSON.stringify({ type: 'config', live_dagger: active }));
  }
}

function closeLiveWs() {
  detachLiveKeyListener();
  if (app.liveWs) {
    try { app.liveWs.close(); } catch { /* ignore */ }
    app.liveWs = null;
  }
  if (app.mode === 'live') app.mic.onBlock = null;
}

function openLiveWs() {
  closeLiveWs();
  if (!app.mic.active) return;

  const ws = new WebSocket(wsUrl('/ws/live'));
  ws.binaryType = 'arraybuffer';
  app.liveWs = ws;

  ws.onopen = () => {
    if (app.liveSubmode === 'guided' && !app.guidedWord) {
      app.guidedWord = generateGuidedWord();
    }
    app.mic.restartCounter();
    ws.send(JSON.stringify({
      type: 'config',
      sample_rate: app.mic.sampleRate,
      restart_cal: true,
      threshold_mult: Number(el('onset-slider').value),
      guided_word: app.liveSubmode === 'guided' ? app.guidedWord : '',
      live_dagger: Boolean(app.liveDaggerEnabled && app.activeProfile !== 'm2_air_base'),
    }));
    syncLiveDaggerState();
    // Automatically measure 1.5s ambient room floor before arming pure-audio onset detection
    ws.send(JSON.stringify({ type: 'calibrate_floor', duration_sec: 1.5 }));
    app.mic.onBlock = samples => {
      if (ws.readyState === WebSocket.OPEN && app.mode === 'live') {
        ws.send(samples.buffer.slice(samples.byteOffset, samples.byteOffset + samples.byteLength));
      }
    };
  };

  ws.onmessage = ({ data }) => {
    const msg = JSON.parse(data);
    if (msg.type === 'ready' || msg.type === 'config_ack' || msg.type === 'arm_state') {
      if (msg.floor_dbfs != null) el('stat-floor').textContent = `${Number(msg.floor_dbfs).toFixed(1)} dB`;
      app.liveArmed = Boolean(msg.armed);
      app.liveFloorCalibrated = Boolean(msg.floor_calibrated);
      updateLiveArmUi();
      app.scope.setMeter(msg);
    } else if (msg.type === 'floor_cal_started') {
      app.liveArmed = false;
      el('btn-arm').disabled = true;
      el('btn-arm').textContent = 'Calibrating…';
      el('floor-label').textContent = 'Hold still (1.5s)…';
      el('floor-fill').style.width = '5%';
      el('signal-source-tag').textContent = 'CALIBRATING FLOOR';
      el('signal-source-tag').className = 'micro-tag warn';
    } else if (msg.type === 'floor_cal_progress') {
      el('floor-fill').style.width = `${Math.round((msg.progress || 0) * 100)}%`;
    } else if (msg.type === 'floor_cal_done') {
      el('floor-fill').style.width = '0%';
      el('floor-label').textContent = `Floor ${msg.floor_dbfs.toFixed(0)} dB`;
      el('stat-floor').textContent = `${msg.floor_dbfs.toFixed(1)} dB`;
      app.liveFloorCalibrated = true;
      app.liveArmed = Boolean(msg.armed);
      updateLiveArmUi();
      syncLiveDaggerState();
      app.scope.setMeter(msg);
      setTimeout(() => { el('floor-label').textContent = 'Floor 1.5s'; }, 2200);
    } else if (msg.type === 'meter') {
      el('stat-rej').textContent = String(msg.rejected_count ?? 0);
      app.scope.setMeter(msg);
    } else if (msg.type === 'noise_rejected') {
      el('stat-rej').textContent = String(msg.rejected_count ?? 0);
      app.noiseBlockedCount += 1;
      renderLiveWordReadout();
    } else if (msg.type === 'phrase_reset') {
      app.liveSteps = [];
      app.liveCurWord = { raw_word: '', best_word: '', top3_words: [] };
      if (msg.clear_history !== false) {
        app.liveWordCommitted = [];
        app.liveWordStats = null;
        app.liveConfWindow = [];
        app.noiseBlockedCount = 0;
      }
      app.kbdViz.resetHistory();
      app.embedViz.clearLiveTrail();
      renderLiveWordReadout();
    } else if (msg.type === 'phrase_undone') {
      const steps = msg.cur_steps || [];
      app.liveSteps = steps;
      app.liveCurWord = {
        raw_word: msg.raw_word || '',
        best_word: msg.best_word || '',
        top3_words: msg.top3_words || [],
      };
      app.liveWordCommitted = msg.committed_words || [];
      app.liveWordStats = msg.stats || null;
      app.kbdViz.setSteps(steps);
      if (!steps.length) {
        app.embedViz.clearLiveTrail();
      }
      renderLiveWordReadout();
    } else if (msg.type === 'keystroke') {
      handleLiveKeystroke(msg);
    } else if (msg.type === 'word_committed') {
      if (msg.infer_ms != null) recordLatency(msg.infer_ms);
      if (msg.snr_db != null) el('stat-snr').textContent = `${Number(msg.snr_db).toFixed(1)} dB`;
      if (msg.probs_27) {
        app.scope.addClickMarker(' ', '#60a5fa');
        app.kbdViz.pushStep(msg);
      }
      if (msg.emb_2d) {
        app.embedViz.pushLivePoint(msg.emb_2d, msg.top3_acoustic?.[0]?.label, msg.nearest_centroids);
      }
      app.liveWordCommitted = msg.committed_words || [];
      app.liveWordStats = msg.stats || null;
      app.liveCurWord = { raw_word: '', best_word: '', top3_words: [] };
      app.liveSteps = [];
      if (app.liveSubmode === 'guided') {
        app.guidedWord = generateGuidedWord();
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'config', guided_word: app.guidedWord }));
        }
      }
      renderLiveWordReadout();
    } else if (msg.type === 'live_tsne_update') {
      app.embedViz.applyLiveUpdate(msg, { appendTraj: false });
      el('live-tsne-pill').hidden = false;
      el('live-tsne-pill').textContent = `DAgger · #${msg.step}`;
      if (msg.val_top1 != null) {
        updateTelemetry({
          ...app.activeMeta,
          val_top1: msg.val_top1,
          val_top3: msg.val_top3 ?? app.activeMeta.val_top3,
          cluster_sep: msg.cluster_sep ?? app.activeMeta.cluster_sep,
          per_key_acc: msg.per_key_acc ?? app.activeMeta.per_key_acc,
          dagger_rolling_acc: msg.dagger_rolling_acc ?? app.activeMeta.dagger_rolling_acc,
          dagger_errors_total: msg.dagger_errors_total ?? app.activeMeta.dagger_errors_total,
          dagger_updates: msg.step ?? app.activeMeta.dagger_updates,
          room_hard_noise_total: msg.room_hard_noise_total ?? app.activeMeta.room_hard_noise_total,
        });
      }
    } else if (msg.type === 'word_taught') {
      if (msg.meta) updateTelemetry(msg.meta);
      el('kbd-summary').textContent = `✓ DAgger learned '${msg.target_word}' (${msg.n_corrected}/${msg.n_chars} corrected)`;
    } else if (msg.type === 'live_dagger_sample') {
      const snapN = msg.room_hard_noise_total ?? app.activeMeta.room_hard_noise_total ?? 0;
      el('tel-room-n').textContent = `${msg.total_room_samples} keys · ${snapN} snaps`;
      if (el('tel-dagger-acc') && msg.dagger_rolling_acc != null) {
        el('tel-dagger-acc').textContent = `${Math.round(msg.dagger_rolling_acc * 100)}% (30)`;
      }
    } else if (msg.type === 'hard_noise_saved') {
      const snapN = msg.room_hard_noise_total ?? 0;
      const roomN = app.activeMeta.room_sample_total || 0;
      el('tel-room-n').textContent = `${roomN} keys · ${snapN} snaps`;
      el('kbd-summary').textContent =
        `🚫 Auto-captured snap -> ${msg.was_blocked ? 'blocked ✓' : `was '${msg.false_key}' (5× noise)`} · ${snapN} snaps`;
    } else if (msg.type === 'noise_taught') {
      if (msg.meta) updateTelemetry(msg.meta);
      app.noiseBlockedCount += 1;
      renderLiveWordReadout();
      el('kbd-summary').textContent = `🚫 Taught snap/noise rejection (#${msg.room_hard_noise_total ?? 0} total)`;
    } else if (msg.type === 'live_dagger_notice') {
      el('kbd-summary').textContent = msg.detail || 'DAgger notice';
    }
  };
}

function updateLiveArmUi() {
  const btn = el('btn-arm');
  if (!app.mic.active || app.mode !== 'live') {
    btn.disabled = true;
    btn.textContent = '⏸ Pause';
    return;
  }
  btn.disabled = !app.liveFloorCalibrated;
  btn.textContent = app.liveArmed ? '⏸ Pause' : '▶ Arm';
  if (app.liveFloorCalibrated) {
    el('signal-source-tag').textContent = app.liveArmed ? 'ARMED · 44.1 kHz' : 'PAUSED';
    el('signal-source-tag').className = app.liveArmed ? 'micro-tag emerald' : 'micro-tag warn';
  }
}

function handleLiveKeystroke(msg) {
  recordLatency(msg.infer_ms);
  el('stat-snr').textContent = `${Number(msg.snr_db).toFixed(1)} dB`;
  app.scope.addClickMarker(msg.raw_char, '#34d399');
  app.liveSteps.push(msg);
  const p1 = msg.top3_acoustic?.[0]?.prob;
  if (typeof p1 === 'number') {
    app.liveConfWindow.push(p1);
    if (app.liveConfWindow.length > 30) app.liveConfWindow.shift();
  }
  app.kbdViz.pushStep(msg);
  app.embedViz.pushLivePoint(msg.emb_2d, msg.top3_acoustic?.[0]?.label, msg.nearest_centroids);
  app.liveCurWord = {
    raw_word: msg.raw_word || '',
    best_word: msg.best_word || '',
    top3_words: msg.top3_words || [],
  };
  renderLiveWordReadout();
}

// ---------------------------------------------------------------------------
// CALIBRATE ROOM Mode (ONLY mode that attaches a keyboard listener!)
// ---------------------------------------------------------------------------

function detachCalKeyListener() {
  if (app.calKeyListenerAttached) {
    window.removeEventListener('keydown', onCalKeydown);
    app.calKeyListenerAttached = false;
  }
}

function attachCalKeyListener() {
  if (!app.calKeyListenerAttached) {
    window.addEventListener('keydown', onCalKeydown);
    app.calKeyListenerAttached = true;
  }
}

function closeCalWs() {
  if (app.calWs) {
    try { app.calWs.close(); } catch { /* ignore */ }
    app.calWs = null;
  }
  if (app.mode === 'calibrate') app.mic.onBlock = null;
}

function openCalWs() {
  closeCalWs();
  const ws = new WebSocket(wsUrl('/ws/calibrate'));
  ws.binaryType = 'arraybuffer';
  app.calWs = ws;

  ws.onopen = () => {
    app.mic.onBlock = samples => {
      if (ws.readyState === WebSocket.OPEN && app.mode === 'calibrate' && ['floor', 'sync', 'typing'].includes(app.calPhase)) {
        ws.send(samples.buffer.slice(samples.byteOffset, samples.byteOffset + samples.byteLength));
      }
    };
  };

  ws.onmessage = ({ data }) => {
    const msg = JSON.parse(data);
    if (msg.type === 'cal_ready') {
      app.calCounts = msg.counts || app.calCounts;
      app.calPerKeyAcc = msg.per_key_acc || app.calPerKeyAcc;
      const totalRoom = msg.total_room_samples || 0;
      renderQwertyCalibrationHeatmap();
      el('btn-adapt-lora').disabled = app.activeProfile === 'm2_air_base' || totalRoom === 0;
      el('btn-cal-save-test').disabled = app.activeProfile === 'm2_air_base' || totalRoom === 0;
      if (app.mode === 'calibrate') updateCalReadOnlyUi();
    } else if (msg.type === 'floor_progress') {
      el('cal-prog-track').hidden = false;
      el('cal-prog-bar').style.width = `${Math.round(msg.progress * 100)}%`;
    } else if (msg.type === 'floor_done') {
      el('stat-floor').textContent = `${msg.floor_dbfs.toFixed(1)} dB`;
      enterCalSyncPhase();
    } else if (msg.type === 'sync_tap_measured') {
      el('cal-status-msg').textContent = `Sync tap ${msg.tap_index}/5: ${msg.tap_offset_ms} ms (median ${msg.median_offset_ms} ms)`;
      if (msg.tap_index >= 5 && app.calPhase === 'sync') {
        enterCalTypingPhase();
      }
    } else if (msg.type === 'sample_saved') {
      app.calCounts = msg.counts;
      const minC = msg.min_key_count || 0;
      const gCh = msg.key_label === 'space' ? ' ' : msg.key_label;
      const pCh = msg.pred_top1 === 'space' ? ' ' : (msg.pred_top1 || '?');
      app.daggerGuessItems.push({ ch: pCh, ok: Boolean(msg.pred_correct), expected: gCh });
      if (app.daggerGuessItems.length > 48) app.daggerGuessItems.shift();
      renderDaggerFeed(msg);

      const snapN = msg.room_hard_noise_total ?? app.activeMeta.room_hard_noise_total ?? 0;
      el('tel-room-n').textContent = `${msg.total_room_samples} keys · ${snapN} snaps`;
      el('stat-snr').textContent = `${Number(msg.snr_db).toFixed(1)} dB`;
      const accStr = msg.dagger_rolling_acc != null ? `${Math.round(msg.dagger_rolling_acc * 100)}%` : '—';
      if (el('dg-kpi-acc')) {
        el('dg-kpi-acc').textContent = accStr;
        el('dg-kpi-err').textContent = String(msg.dagger_errors_total ?? 0);
        el('dg-kpi-snap').textContent = String(snapN);
        el('dg-kpi-upd').textContent = `#${msg.dagger_updates ?? 0}`;
      }
      if (el('tel-dagger-acc') && msg.dagger_rolling_acc != null) {
        el('tel-dagger-acc').textContent = `${Math.round(msg.dagger_rolling_acc * 100)}% (30)`;
      }
      el('cal-status-msg').textContent =
        `DAgger '${msg.key_label}' -> pred '${msg.pred_top1}' ${msg.pred_correct ? '✓' : '✗ (4× weight)'} · ${msg.total_room_samples} keys (min ${minC}/key) · Live Acc ${accStr}`;
      el('btn-adapt-lora').disabled = false;
      el('btn-cal-save-test').disabled = false;
      app.scope.addClickMarker(msg.key_label === 'space' ? ' ' : msg.key_label, msg.pred_correct ? '#34d399' : '#f87171');
      app.embedViz.pushLivePoint(msg.emb_2d, msg.pred_top1, msg.nearest_centroids);
      renderQwertyCalibrationHeatmap(msg.key_label);
    } else if (msg.type === 'hard_noise_saved') {
      app.daggerGuessItems.push({ ch: '🚫', ok: true, noise: true, expected: `snap (false '${msg.false_key}')` });
      if (app.daggerGuessItems.length > 48) app.daggerGuessItems.shift();
      renderDaggerFeed();
      const snapN = msg.room_hard_noise_total ?? 0;
      const roomN = app.activeMeta.room_sample_total || 0;
      el('tel-room-n').textContent = `${roomN} keys · ${snapN} snaps`;
      if (el('dg-kpi-snap')) el('dg-kpi-snap').textContent = String(snapN);
      el('btn-cal-save-test').disabled = false;
      app.scope.addClickMarker('∅', '#fbbf24');
      el('cal-status-msg').textContent =
        `Snap/tap -> ${msg.was_blocked ? 'blocked ✓' : `false '${msg.false_key}' (5× noise weight)`} · ${snapN} snaps learned`;
    } else if (msg.type === 'live_tsne_update') {
      app.embedViz.applyLiveUpdate(msg, { appendTraj: false });
      el('live-tsne-pill').hidden = false;
      el('live-tsne-pill').textContent = `DAgger · #${msg.step}`;
      if (msg.per_key_acc) {
        app.calPerKeyAcc = msg.per_key_acc;
        renderQwertyCalibrationHeatmap();
      }
      const sepStr = msg.cluster_sep != null ? Number(msg.cluster_sep).toFixed(3) : '—';
      const dgAcc = msg.dagger_rolling_acc != null ? `${Math.round(msg.dagger_rolling_acc * 100)}%` : '—';
      const snapN = msg.room_hard_noise_total ?? app.activeMeta.room_hard_noise_total ?? 0;
      if (msg.val_top1 != null) {
        const t1 = `${(msg.val_top1 * 100).toFixed(1)}%`;
        const t3 = msg.val_top3 != null ? `${(msg.val_top3 * 100).toFixed(1)}%` : '—';
        el('tel-acc').textContent = `${t1} / ${t3}`;
        el('embed-val-acc').textContent = t1;
      }
      if (el('tel-sep')) el('tel-sep').textContent = sepStr;
      if (el('tel-dagger-acc') && msg.dagger_rolling_acc != null) {
        el('tel-dagger-acc').textContent = `${dgAcc} (30)`;
        el('embed-room-chip').hidden = false;
        if (el('embed-room-lbl')) el('embed-room-lbl').textContent = 'DAGGER LIVE';
        el('embed-room-acc').textContent = dgAcc;
      }
      if (el('dg-kpi-acc')) {
        el('dg-kpi-acc').textContent = dgAcc;
        el('dg-kpi-err').textContent = String(msg.dagger_errors_total ?? 0);
        el('dg-kpi-snap').textContent = String(snapN);
        el('dg-kpi-upd').textContent = `#${msg.step}`;
      }
      el('dagger-hint').textContent = `${msg.update_ms} ms`;
      el('cal-status-msg').textContent =
        `DAgger #${msg.step}: Live Key Acc ${dgAcc} · errors ${msg.dagger_errors_total ?? 0} · snaps ${snapN} · Sep ${sepStr} · ${msg.update_ms} ms`;
    } else if (msg.type === 'dagger_saved') {
      updateTelemetry(msg.meta);
      void loadProfileEmbeddings(app.activeProfile);
      void refreshProfilesList();
      el('cal-status-msg').textContent = `Saved DAgger weights for '${app.activeProfile}'! Switching to LIVE DECODE…`;
      setTimeout(() => setMode('live'), 180);
    } else if (msg.type === 'adapt_progress') {
      const pct = Math.round((msg.epoch / Math.max(1, msg.epochs)) * 100);
      el('cal-prog-track').hidden = false;
      el('cal-prog-bar').style.width = `${pct}%`;
      const lossStr = msg.loss != null ? ` · loss ${msg.loss.toFixed(3)}` : '';
      el('cal-status-msg').textContent = `Full Overfit SupCon CQT-120: Epoch ${msg.epoch}/${msg.epochs}${lossStr}`;
      if (msg.frame) {
        app.embedViz.applyLiveUpdate(msg.frame, { appendTraj: true });
        el('live-tsne-pill').hidden = false;
        el('live-tsne-pill').textContent = `FIT Ep ${msg.epoch}/${msg.epochs}`;
        const maxIdx = Math.max(0, app.embedViz.trajectory.length - 1);
        el('epoch-slider').max = String(maxIdx);
        el('epoch-slider').value = String(maxIdx);
        el('epoch-slider').disabled = maxIdx <= 0;
        el('btn-watch-adapt').disabled = maxIdx <= 0;
      }
    } else if (msg.type === 'adapt_done') {
      app.calPhase = 'idle';
      el('cal-prog-track').hidden = true;
      el('live-tsne-pill').hidden = true;
      el('btn-adapt-lora').disabled = false;
      el('btn-adapt-lora').textContent = '⚡ Full Overfit (12 ep)';
      el('btn-cal-start').textContent = 'Start Capture';
      updateTelemetry(msg.meta);
      void loadProfileEmbeddings(app.activeProfile);
      void refreshProfilesList();
      el('cal-banner').hidden = false;
      el('dagger-stage').hidden = true;
      el('cal-prompt').hidden = true;
      el('cal-banner').innerHTML =
        `Full Overfit saved! <b>${msg.meta.train_mode}</b> · Val Top-1 <b>${(msg.meta.val_top1 * 100).toFixed(1)}%</b>` +
        (msg.meta.room_val_top1 != null ? ` · Room Held-Out (last 15%) <b>${(msg.meta.room_val_top1 * 100).toFixed(1)}%</b> (n=${msg.meta.room_val_n})` : '');
      updateCalStepBadges();
    } else if (msg.type === 'adapt_error') {
      app.calPhase = 'idle';
      el('cal-prog-track').hidden = true;
      el('live-tsne-pill').hidden = true;
      el('btn-adapt-lora').disabled = false;
      el('btn-adapt-lora').textContent = '⚡ Full Overfit (12 ep)';
      el('cal-status-msg').textContent = `Adaptation error: ${msg.detail}`;
    }
  };
}

function renderDaggerFeed(latestMsg = null) {
  const expertEl = el('dagger-expert-line');
  const guessEl = el('dagger-guess-line');
  if (!app.daggerExpertChars.length) {
    expertEl.innerHTML = '<span class="placeholder">Type any English words + Space freely (DAgger adapts on every word)…</span>';
  } else {
    expertEl.textContent = app.daggerExpertChars.slice(-48).map(c => (c === ' ' ? '·' : c)).join('');
  }

  if (!app.daggerGuessItems.length) {
    guessEl.replaceChildren();
  } else {
    const nodes = app.daggerGuessItems.slice(-48).map(it => {
      const sp = document.createElement('span');
      sp.className = it.noise ? 'dg-noise' : it.ok ? 'dg-ok' : 'dg-err';
      sp.textContent = it.ch === ' ' ? '·' : it.ch;
      if (it.expected) sp.title = it.noise ? it.expected : `Expected '${it.expected === ' ' ? 'space' : it.expected}'`;
      return sp;
    });
    guessEl.replaceChildren(...nodes);
  }

  if (latestMsg && latestMsg.dagger_rolling_acc != null) {
    el('dagger-hint').textContent = `Last update #${latestMsg.dagger_updates ?? 0}`;
  }
}

async function refreshProfilesList() {
  const res = await fetch('/api/profiles');
  if (!res.ok) return;
  const data = await res.json();
  populateProfileDropdown(data.profiles || [], data.active_profile);
}

function updateCalStepBadges() {
  const f = el('cstep-floor');
  const s = el('cstep-sync');
  const t = el('cstep-type');
  f.className = 'cstep' + (app.calPhase === 'floor' ? ' active' : ['sync', 'typing'].includes(app.calPhase) ? ' done' : '');
  s.className = 'cstep' + (app.calPhase === 'sync' ? ' active' : app.calPhase === 'typing' ? ' done' : '');
  t.className = 'cstep' + (app.calPhase === 'typing' ? ' active' : '');
}

function updateCalReadOnlyUi() {
  const isBase = app.activeProfile === 'm2_air_base';
  el('btn-cal-start').disabled = isBase;
  el('btn-cal-skip-sync').disabled = isBase;
  if (isBase) {
    el('btn-adapt-lora').disabled = true;
    el('btn-cal-save-test').disabled = true;
    if (app.calPhase === 'idle') {
      el('cal-banner').hidden = false;
      el('dagger-stage').hidden = true;
      el('cal-prompt').hidden = true;
      el('cal-banner').innerHTML =
        '<code>m2_air_base</code> is the protected base profile. ' +
        '<button id="btn-auto-dagger" class="mini-btn emerald-solid">⚡ Start DAgger (Auto Room Profile)</button> ' +
        '<button id="btn-inline-new-prof" class="mini-btn primary">+ Named Profile</button>';
      el('btn-auto-dagger')?.addEventListener('click', () => void startAutoDaggerFlow());
      el('btn-inline-new-prof')?.addEventListener('click', openProfileModal);
    }
  } else if (app.calPhase === 'idle') {
    el('cal-banner').hidden = false;
    el('dagger-stage').hidden = true;
    el('cal-prompt').hidden = true;
    el('cal-banner').innerHTML =
      'Click <b>Start Capture</b> (2s silence + 5 Space taps) or <b>Quick Type</b>, type any words + Space freely (DAgger adapts live on every word), then click <b>💾 Save &amp; Test Live</b>.';
  }
}

async function startAutoDaggerFlow() {
  const now = new Date();
  const hh = String(now.getHours()).padStart(2, '0');
  const mm = String(now.getMinutes()).padStart(2, '0');
  const ss = String(now.getSeconds()).padStart(2, '0');
  const name = `dagger_${hh}${mm}_${ss}`;
  const res = await fetch('/api/profiles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, init_mode: 'm2_air_base', clone_from: 'm2_air_base' }),
  });
  if (!res.ok) {
    openProfileModal();
    return;
  }
  const data = await res.json();
  populateProfileDropdown(data.profiles || [], data.active_profile);
  app.activeProfile = data.active_profile;
  updateTelemetry(data.meta);
  await loadProfileEmbeddings(data.active_profile);
  app.daggerExpertChars = [];
  app.daggerGuessItems = [];
  renderDaggerFeed();
  el('btn-cal-save-test').disabled = true;
  updateCalReadOnlyUi();
  void startCalibrationFlow(false);
}

async function startCalibrationFlow(skipSync = false) {
  if (app.activeProfile === 'm2_air_base') {
    void startAutoDaggerFlow();
    return;
  }
  if (!app.mic.active) {
    await toggleMic();
    if (!app.mic.active) return;
  }
  if (!app.calWs || app.calWs.readyState !== WebSocket.OPEN) {
    openCalWs();
    await new Promise(r => setTimeout(r, 200));
  }
  if (!app.calWs || app.calWs.readyState !== WebSocket.OPEN) return;

  attachCalKeyListener();
  app.mic.restartCounter();
  app.calWs.send(JSON.stringify({
    type: 'start_session',
    sample_rate: app.mic.sampleRate,
    keep_calibration: skipSync,
  }));

  el('btn-cal-start').textContent = 'Stop Capture';
  if (skipSync) {
    enterCalTypingPhase();
  } else {
    app.calPhase = 'floor';
    updateCalStepBadges();
    el('cal-banner').hidden = false;
    el('dagger-stage').hidden = true;
    el('cal-prompt').hidden = true;
    el('cal-sync-dots').hidden = true;
    el('cal-prog-track').hidden = false;
    el('cal-prog-bar').style.width = '5%';
    el('cal-banner').innerHTML = '<b>Step 1/3 — Room Floor:</b> Hands off keyboard for 2 seconds…';
    app.calWs.send(JSON.stringify({ type: 'start_floor', duration_sec: 2.0 }));
  }
}

function stopCalibrationCapture() {
  app.calPhase = 'idle';
  updateCalStepBadges();
  el('btn-cal-start').textContent = 'Start Capture';
  el('cal-prog-track').hidden = true;
  el('cal-sync-dots').hidden = true;
  el('cal-prompt').hidden = true;
  el('dagger-stage').hidden = true;
  el('cal-banner').hidden = false;
  el('cal-banner').innerHTML = 'Capture paused (samples + DAgger weights ready). Click <b>Start Capture</b> / <b>Quick Type</b> to type more, or <b>💾 Save &amp; Test Live</b>.';
}

function enterCalSyncPhase() {
  app.calPhase = 'sync';
  app.calSyncCount = 0;
  app.calSyncReadyAt = performance.now() + 250;
  updateCalStepBadges();
  el('cal-prog-track').hidden = true;
  el('cal-prompt').hidden = true;
  el('dagger-stage').hidden = true;
  el('cal-banner').hidden = false;
  el('cal-sync-dots').hidden = false;
  el('cal-banner').innerHTML = '<b>Step 2/3 — Latency Sync:</b> Tap <b>Space</b> 5 times (~0.8 s pause between taps).';
  renderSyncDots();
  el('cal-stage').focus();
}

function renderSyncDots() {
  const dots = Array.from(el('cal-sync-dots').children);
  dots.forEach((d, idx) => {
    d.classList.toggle('done', idx < app.calSyncCount);
    d.classList.toggle('ready', idx === app.calSyncCount);
  });
}

function enterCalTypingPhase() {
  app.calPhase = 'typing';
  updateCalStepBadges();
  el('cal-sync-dots').hidden = true;
  el('cal-prog-track').hidden = true;
  el('cal-banner').hidden = true;
  el('dagger-stage').hidden = false;
  el('cal-prompt').hidden = false;
  renderDaggerFeed();
  pushNextCalPrompt();
  el('cal-stage').focus();
}

function pushNextCalPrompt() {
  app.calPromptText = generateAdaptiveCalibrationPrompt();
  app.calCursor = 0;
  app.calTyped = [];
  renderCalPrompt();
}

function renderCalPrompt() {
  const root = el('cal-prompt');
  const spans = Array.from(app.calPromptText, (ch, idx) => {
    const sp = document.createElement('span');
    sp.textContent = ch === ' ' ? '·' : ch;
    if (idx < app.calCursor) sp.className = app.calTyped[idx] ? 'done' : 'wrong';
    else if (idx === app.calCursor) sp.className = 'cur';
    return sp;
  });
  root.replaceChildren(...spans);
}

function onCalKeydown(event) {
  if (app.mode !== 'calibrate') return;
  if (event.repeat || event.metaKey || event.ctrlKey || event.altKey) return;
  const tag = document.activeElement?.tagName;
  if (['INPUT', 'SELECT', 'TEXTAREA'].includes(tag)) return;
  if (app.calPhase !== 'sync' && app.calPhase !== 'typing') return;

  const perfMs = performance.now();
  const code = event.code;
  if (code === 'Space' || code === 'Backspace') event.preventDefault();

  const sampleIdx = app.mic.estimateSampleIndex(perfMs);

  if (app.calPhase === 'sync') {
    if (code === 'Space' && perfMs >= app.calSyncReadyAt && app.calSyncCount < 5) {
      app.calSyncCount += 1;
      app.calSyncReadyAt = perfMs + 750;
      renderSyncDots();
      if (app.calWs?.readyState === WebSocket.OPEN) {
        app.calWs.send(JSON.stringify({ type: 'sync_tap', sample_index: sampleIdx }));
      }
    }
    return;
  }

  if (code === 'Backspace') {
    if (app.calCursor > 0) {
      app.calCursor -= 1;
      app.calTyped.pop();
      renderCalPrompt();
    }
    return;
  }

  // DAgger free-typing: accept ANY valid a-z or Space key unconditionally!
  const actualChar = codeToChar(code);
  if (!actualChar) return;
  const keyLabel = actualChar === ' ' ? 'space' : actualChar;
  if (!ALL_27.includes(keyLabel)) return;

  app.daggerExpertChars.push(actualChar);
  if (app.daggerExpertChars.length > 48) app.daggerExpertChars.shift();
  renderDaggerFeed();

  if (app.calWs?.readyState === WebSocket.OPEN) {
    app.calWs.send(JSON.stringify({ type: 'keydown', key_label: keyLabel, sample_index: sampleIdx }));
  }

  // Optional prompt cursor hint
  const expectedChar = app.calPromptText[app.calCursor];
  if (expectedChar === actualChar) {
    app.calTyped.push(true);
    app.calCursor += 1;
    if (app.calCursor >= app.calPromptText.length) {
      pushNextCalPrompt();
    } else {
      renderCalPrompt();
    }
  }
}

function triggerLoraAdaptation() {
  if (!app.calWs || app.calWs.readyState !== WebSocket.OPEN) {
    openCalWs();
    setTimeout(triggerLoraAdaptation, 250);
    return;
  }
  app.calPhase = 'adapting';
  updateCalStepBadges();
  el('btn-adapt-lora').disabled = true;
  el('btn-adapt-lora').textContent = 'Overfitting…';
  el('cal-prog-track').hidden = false;
  el('cal-prog-bar').style.width = '2%';
  el('cal-status-msg').textContent = 'Starting Full Overfit SupCon CQT-120 (12 epochs)…';
  app.calWs.send(JSON.stringify({
    type: 'overfit_room',
    mix_mode: el('cal-mix-mode').value,
    epochs: 12,
  }));
}

// ---------------------------------------------------------------------------
// REPLAY Mode (20 Real Monkeytype Prompts + Audible WAV + Synced Viz)
// ---------------------------------------------------------------------------

function populateReplayDropdowns(datasets) {
  const dsSel = el('replay-dataset');
  dsSel.replaceChildren();
  for (const ds of datasets) {
    dsSel.appendChild(new Option(ds.label, ds.id));
  }
}

function populateReplayPrompts(dsId, selectedPid = null) {
  const ds = app.replayDatasets.find(d => d.id === dsId);
  const pSel = el('replay-prompt');
  pSel.replaceChildren();
  if (!ds) return;
  for (const p of ds.prompts) {
    const snip = p.typed_text.length > 26 ? p.typed_text.slice(0, 25) + '…' : p.typed_text;
    const label = `#${String(p.prompt_id + 1).padStart(2, '0')} · ${snip}`;
    pSel.appendChild(new Option(label, String(p.prompt_id)));
  }
  if (selectedPid != null) pSel.value = String(selectedPid);
}

function stopReplayPlayback() {
  app.replayPlaying = false;
  cancelAnimationFrame(app.replayRaf);
  if (app.replaySource) {
    try { app.replaySource.stop(); } catch { /* ignore */ }
    app.replaySource.disconnect();
    app.replaySource = null;
  }
  el('btn-replay-play').textContent = '▶ Play';
}

async function loadCurrentReplayPrompt(autoPlay = false) {
  stopReplayPlayback();
  const dsId = el('replay-dataset').value;
  const pid = Number(el('replay-prompt').value);
  if (!dsId || Number.isNaN(pid)) return;

  el('btn-replay-play').disabled = true;
  el('btn-replay-play').textContent = 'Loading…';

  const [traceRes, wavRes] = await Promise.all([
    fetch(`/api/replay/${encodeURIComponent(dsId)}/${pid}`),
    fetch(`/api/replay/${encodeURIComponent(dsId)}/${pid}/audio.wav`),
  ]);
  if (!traceRes.ok || !wavRes.ok) {
    el('btn-replay-play').textContent = '▶ Play';
    el('btn-replay-play').disabled = false;
    return;
  }

  const data = await traceRes.json();
  const wavBuf = await wavRes.arrayBuffer();
  if (!app.replayAudioCtx) {
    app.replayAudioCtx = new AudioContext({ sampleRate: 44100 });
    app.replayAnalyser = app.replayAudioCtx.createAnalyser();
  }
  app.replayAudioBuf = await app.replayAudioCtx.decodeAudioData(wavBuf);
  app.replayData = data;
  app.replayStepIdx = -1;
  app.replayOffsetSec = 0;

  // Render real 44.1 kHz prompt waveform + 0..22 kHz spectrogram directly onto SignalScope
  const pcm = app.replayAudioBuf.getChannelData(0);
  const markers = data.steps.map(st => ({
    time_s: st.time_s,
    ok: st.raw_char === st.ref_char,
  }));
  app.scope.setStaticReplayBuffer(pcm, app.replayAudioBuf.sampleRate, markers, 0);
  el('stat-lvl').textContent = '44.1k WAV';
  el('stat-snr').textContent = `${data.n_chars} clicks`;

  const scrub = el('replay-scrub');
  scrub.min = '0';
  scrub.max = String(Math.max(0, data.steps.length));
  scrub.value = '0';

  app.kbdViz.resetHistory();
  app.embedViz.clearLiveTrail();
  renderDecodedReadout({ target: data.typed_text });

  el('btn-replay-play').disabled = false;
  el('btn-replay-play').textContent = '▶ Play';
  el('signal-source-tag').textContent = `REPLAY · ${dsId.toUpperCase()} #${pid + 1}`;
  el('signal-source-tag').className = 'micro-tag accent';

  if (autoPlay) startReplayPlayback();
}

function applyReplayStep(stepIdx, emitMarker = true) {
  const data = app.replayData;
  if (!data) return;
  if (stepIdx < 0) {
    app.replayStepIdx = -1;
    app.kbdViz.resetHistory();
    app.embedViz.clearLiveTrail();
    renderDecodedReadout({ target: data.typed_text });
    el('replay-scrub').value = '0';
    return;
  }
  const clamped = Math.min(data.steps.length - 1, stepIdx);
  const stepsSoFar = data.steps.slice(0, clamped + 1);
  const st = data.steps[clamped];
  const isEnd = clamped === data.steps.length - 1;

  app.replayStepIdx = clamped;
  el('replay-scrub').value = String(clamped + 1);

  app.kbdViz.setSteps(stepsSoFar, clamped);
  app.embedViz.pushLivePoint(st.emb_2d, st.top3_acoustic?.[0]?.label, st.nearest_centroids);
  app.scope.updateStaticPlayhead(st.time_s, clamped);

  const beamText = isEnd
    ? (app.lmMode === 'dict_lm' ? data.dict_lm_text : data.char_3gram_text)
    : st[app.lmMode].best_text;
  const mRaw = isEnd ? data.final_metrics.raw : st.metrics_raw;
  const mBeam = isEnd
    ? (app.lmMode === 'dict_lm' ? data.final_metrics.dict_lm : data.final_metrics.char_3gram)
    : (app.lmMode === 'dict_lm' ? st.metrics_dict : st.metrics_char);

  renderDecodedReadout({
    target: data.typed_text,
    raw: st.raw_text,
    beam: beamText,
    metricsRaw: mRaw,
    metricsBeam: mBeam,
  });
}

async function startReplayPlayback() {
  if (!app.replayData || !app.replayAudioBuf) {
    await loadCurrentReplayPrompt(false);
    if (!app.replayData) return;
  }
  if (app.replayStepIdx >= app.replayData.steps.length - 1) {
    app.replayOffsetSec = 0;
    app.replayStepIdx = -1;
    app.kbdViz.resetHistory();
    app.embedViz.clearLiveTrail();
  }

  await app.replayAudioCtx.resume();
  const src = app.replayAudioCtx.createBufferSource();
  src.buffer = app.replayAudioBuf;
  src.playbackRate.value = app.replaySpeed;
  src.connect(app.replayAnalyser);
  app.replayAnalyser.connect(app.replayAudioCtx.destination);

  app.scope.attachAnalyser(app.replayAnalyser, app.replayAudioCtx.sampleRate);
  app.replaySource = src;
  app.replayPlaying = true;
  app.replayStartPerf = performance.now();
  el('btn-replay-play').textContent = '⏸ Pause';

  src.start(0, app.replayOffsetSec);
  src.onended = () => {
    if (app.replayPlaying) {
      applyReplayStep(app.replayData.steps.length - 1, false);
      stopReplayPlayback();
      app.replayOffsetSec = 0;
    }
  };

  const tick = () => {
    if (!app.replayPlaying || !app.replayData) return;
    const elapsedAudioSec = app.replayOffsetSec + ((performance.now() - app.replayStartPerf) / 1000) * app.replaySpeed;
    const steps = app.replayData.steps;
    while (app.replayStepIdx + 1 < steps.length && elapsedAudioSec >= steps[app.replayStepIdx + 1].time_s) {
      applyReplayStep(app.replayStepIdx + 1, true);
    }
    app.scope.updateStaticPlayhead(elapsedAudioSec, app.replayStepIdx);
    if (elapsedAudioSec >= app.replayData.duration_sec + 0.05) {
      applyReplayStep(steps.length - 1, false);
      stopReplayPlayback();
      app.replayOffsetSec = 0;
      return;
    }
    app.replayRaf = requestAnimationFrame(tick);
  };
  app.replayRaf = requestAnimationFrame(tick);
}

// ---------------------------------------------------------------------------
// Mode & LM Switching
// ---------------------------------------------------------------------------

function setMode(nextMode) {
  if (app.mode === nextMode) return;
  stopReplayPlayback();
  if (app.mode === 'calibrate') {
    stopCalibrationCapture();
    detachCalKeyListener();
    closeCalWs();
  }
  if (app.mode === 'live') {
    closeLiveWs();
  }

  app.mode = nextMode;
  document.querySelectorAll('.mode-tabs .seg-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.mode === nextMode);
  });

  // Strict guarantee: isolate key listeners strictly by active mode/toggle
  if (nextMode !== 'calibrate') detachCalKeyListener();
  if (nextMode !== 'live') detachLiveKeyListener();

  el('live-submode-wrap').style.visibility = nextMode === 'live' ? 'visible' : 'hidden';
  el('decode-readout-view').hidden = nextMode === 'calibrate';
  el('calibrate-view').hidden = nextMode !== 'calibrate';
  el('replay-controls').hidden = nextMode !== 'replay';
  el('live-controls').hidden = nextMode !== 'live';
  el('live-word-lanes').hidden = nextMode !== 'live';
  el('replay-text-lanes').hidden = nextMode !== 'replay';
  el('live-word-metrics').hidden = nextMode !== 'live';
  el('replay-metrics').hidden = nextMode !== 'replay';
  el('btn-floor').disabled = !(nextMode === 'live' && app.mic.active);
  el('live-tsne-pill').hidden = true;
  updateLiveArmUi();

  if (nextMode === 'calibrate') {
    app.scope.clearStaticReplay();
    el('kbd-panel-title').textContent = 'ROOM CALIBRATION COVERAGE & ACCURACY (n · %)';
    el('kbd-legend').innerHTML = '<span><i class="sw prn"></i>0</span><span><i class="sw act"></i>1–14</span><span><i class="sw win"></i>≥15 ready (darker = more samples)</span>';
    el('kbd-history-strip').hidden = true;
    renderQwertyCalibrationHeatmap();
    updateCalReadOnlyUi();
    if (app.mic.active) app.scope.attachAnalyser(app.mic.analyser, app.mic.sampleRate);
    openCalWs();
  } else {
    el('kbd-panel-title').textContent = 'KEYBOARD PROBABILITY ACTIVATION MAP';
    el('kbd-legend').innerHTML = '<span class="act-legend"><span>0%</span><i class="act-grad-bar"></i><span>100% (darker = higher p)</span></span>';
    el('kbd-history-strip').hidden = false;
    app.liveSteps = [];
    app.kbdViz.resetHistory();
    if (nextMode === 'live') {
      app.scope.clearStaticReplay();
      if (app.liveSubmode === 'guided' && !app.guidedWord) {
        app.guidedWord = generateGuidedWord();
      }
      if (app.mic.active) {
        app.scope.attachAnalyser(app.mic.analyser, app.mic.sampleRate);
        openLiveWs();
      }
      renderLiveWordReadout();
      syncLiveDaggerState();
    } else if (nextMode === 'replay') {
      void loadCurrentReplayPrompt(false);
    }
  }
}

function setLiveSubmode(sub) {
  app.liveSubmode = sub === 'guided' ? 'guided' : 'blind';
  el('btn-blind').classList.toggle('active', app.liveSubmode === 'blind');
  el('btn-guided').classList.toggle('active', app.liveSubmode === 'guided');
  el('btn-new-prompt').hidden = app.liveSubmode !== 'guided';
  el('live-audio-badge').textContent = app.liveSubmode === 'guided'
    ? 'GUIDED WORD'
    : 'PURE AUDIO';

  if (app.liveSubmode === 'guided' && !app.guidedWord) {
    app.guidedWord = generateGuidedWord();
  }
  resetLivePhrase(false);
  syncLiveDaggerState();
}

function resetLivePhrase(clearHistory = true) {
  app.liveSteps = [];
  app.liveCurWord = { raw_word: '', best_word: '', top3_words: [] };
  if (clearHistory) {
    app.liveWordCommitted = [];
    app.liveWordStats = null;
    app.liveConfWindow = [];
    app.noiseBlockedCount = 0;
  }
  app.kbdViz.resetHistory();
  app.embedViz.clearLiveTrail();
  const targetWord = app.liveSubmode === 'guided' ? app.guidedWord : '';
  renderLiveWordReadout();
  if (app.liveWs?.readyState === WebSocket.OPEN) {
    app.liveWs.send(JSON.stringify({
      type: clearHistory ? 'reset_phrase' : 'reset_word',
      clear_history: clearHistory,
      guided_word: targetWord,
    }));
  }
}

function setLmMode(lm) {
  app.lmMode = lm === 'char_3gram' ? 'char_3gram' : 'dict_lm';
  el('btn-lm-dict').classList.toggle('active', app.lmMode === 'dict_lm');
  el('btn-lm-char').classList.toggle('active', app.lmMode === 'char_3gram');
  el('lbl-beam-lane').textContent = app.lmMode === 'dict_lm' ? 'BEAM + DICT LM' : 'BEAM + CHAR 3-GRAM';

  if (app.mode === 'replay' && app.replayData && app.replayStepIdx >= 0) {
    applyReplayStep(app.replayStepIdx, false);
  }
}

// ---------------------------------------------------------------------------
// New Profile Modal
// ---------------------------------------------------------------------------

function openProfileModal() {
  el('modal-error').hidden = true;
  el('new-profile-name').value = '';
  el('profile-modal').hidden = false;
  setTimeout(() => el('new-profile-name').focus(), 20);
}

function closeProfileModal() {
  el('profile-modal').hidden = true;
}

async function submitNewProfile() {
  const name = el('new-profile-name').value.trim();
  if (!name) {
    el('modal-error').textContent = 'Enter a profile name (e.g. hall_live_1).';
    el('modal-error').hidden = false;
    return;
  }
  const initMode = document.querySelector('input[name="init-mode"]:checked')?.value || 'm2_air_base';
  const res = await fetch('/api/profiles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, init_mode: initMode, clone_from: 'm2_air_base' }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Failed to create profile' }));
    el('modal-error').textContent = err.detail || 'Invalid profile name.';
    el('modal-error').hidden = false;
    return;
  }
  const data = await res.json();
  populateProfileDropdown(data.profiles || [], data.active_profile);
  app.activeProfile = data.active_profile;
  updateTelemetry(data.meta);
  await loadProfileEmbeddings(data.active_profile);
  closeProfileModal();
  setMode('calibrate');
}

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------

function wireEvents() {
  // Mode tabs
  document.querySelectorAll('.mode-tabs .seg-btn').forEach(btn => {
    btn.addEventListener('click', () => setMode(btn.dataset.mode));
  });

  // Live word-by-word controls
  el('btn-blind').addEventListener('click', () => setLiveSubmode('blind'));
  el('btn-guided').addEventListener('click', () => setLiveSubmode('guided'));
  el('btn-new-prompt').addEventListener('click', () => {
    app.guidedWord = generateGuidedWord();
    resetLivePhrase(false);
  });
  el('btn-clear-phrase').addEventListener('click', () => resetLivePhrase(true));
  el('btn-arm').addEventListener('click', () => {
    if (app.liveWs?.readyState === WebSocket.OPEN && app.liveFloorCalibrated) {
      app.liveWs.send(JSON.stringify({ type: 'arm', armed: !app.liveArmed }));
    }
  });
  el('btn-undo').addEventListener('click', () => {
    if (app.liveWs?.readyState === WebSocket.OPEN) {
      app.liveWs.send(JSON.stringify({ type: 'undo_last' }));
    }
  });
  el('btn-live-dagger').addEventListener('click', async () => {
    if (app.activeProfile === 'm2_air_base') {
      const created = await createAndActivateAutoDaggerProfile();
      if (!created) {
        openProfileModal();
        return;
      }
      app.liveDaggerEnabled = true;
      syncLiveDaggerState();
      el('kbd-summary').textContent = `⚡ Live DAgger ON ('${app.activeProfile}') — recording keydowns + snaps while decoding`;
    } else {
      app.liveDaggerEnabled = !app.liveDaggerEnabled;
      syncLiveDaggerState();
      el('kbd-summary').textContent = app.liveDaggerEnabled
        ? `⚡ Live DAgger ON ('${app.activeProfile}'): recording keydowns + snaps continuously`
        : 'Live DAgger paused (decoding remains 100% pure audio)';
    }
  });
  el('btn-commit-word').addEventListener('click', () => {
    if (app.liveWs?.readyState === WebSocket.OPEN) {
      app.liveWs.send(JSON.stringify({ type: 'commit_word' }));
    }
  });

  // Topbar audio controls
  el('btn-mic').addEventListener('click', () => void toggleMic());
  el('btn-floor').addEventListener('click', () => {
    if (app.liveWs?.readyState === WebSocket.OPEN) {
      app.liveWs.send(JSON.stringify({ type: 'calibrate_floor', duration_sec: 1.5 }));
    }
  });
  el('onset-slider').addEventListener('input', e => {
    const v = Number(e.target.value);
    el('onset-val').textContent = `${v.toFixed(1)}×`;
    if (app.liveWs?.readyState === WebSocket.OPEN) {
      app.liveWs.send(JSON.stringify({ type: 'config', threshold_mult: v }));
    }
  });

  // Profile dropdown & modal
  el('profile-select').addEventListener('change', e => void activateProfile(e.target.value));
  el('btn-new-profile').addEventListener('click', openProfileModal);
  el('modal-close').addEventListener('click', closeProfileModal);
  el('modal-cancel').addEventListener('click', closeProfileModal);
  el('modal-create').addEventListener('click', () => void submitNewProfile());
  el('new-profile-name').addEventListener('keydown', e => {
    if (e.key === 'Enter') void submitNewProfile();
    else if (e.key === 'Escape') closeProfileModal();
  });

  // Beam LM switcher
  el('btn-lm-dict').addEventListener('click', () => setLmMode('dict_lm'));
  el('btn-lm-char').addEventListener('click', () => setLmMode('char_3gram'));

  // Embedding adaptation animation & scrubber
  el('btn-watch-adapt').addEventListener('click', () => app.embedViz.playTrajectory(3500));
  el('epoch-slider').addEventListener('input', e => {
    app.embedViz.setTrajectoryPos(Number(e.target.value));
  });

  // Replay controls
  el('replay-dataset').addEventListener('change', e => {
    populateReplayPrompts(e.target.value);
    void loadCurrentReplayPrompt(false);
  });
  el('replay-prompt').addEventListener('change', () => void loadCurrentReplayPrompt(false));
  el('btn-replay-play').addEventListener('click', () => {
    if (app.replayPlaying) {
      const elapsed = app.replayOffsetSec + ((performance.now() - app.replayStartPerf) / 1000) * app.replaySpeed;
      app.replayOffsetSec = Math.max(0, elapsed);
      stopReplayPlayback();
    } else {
      void startReplayPlayback();
    }
  });
  el('btn-replay-speed').addEventListener('click', () => {
    app.replaySpeed = app.replaySpeed === 1.0 ? 0.5 : 1.0;
    el('btn-replay-speed').textContent = `${app.replaySpeed.toFixed(1)}×`;
    if (app.replayPlaying && app.replaySource) {
      const elapsed = app.replayOffsetSec + ((performance.now() - app.replayStartPerf) / 1000) * (app.replaySpeed === 1.0 ? 0.5 : 1.0);
      app.replayOffsetSec = elapsed;
      app.replayStartPerf = performance.now();
      app.replaySource.playbackRate.value = app.replaySpeed;
    }
  });
  el('replay-scrub').addEventListener('input', e => {
    if (app.replayPlaying) stopReplayPlayback();
    const val = Number(e.target.value);
    applyReplayStep(val - 1, false);
    if (app.replayData && val > 0) {
      app.replayOffsetSec = app.replayData.steps[Math.min(app.replayData.steps.length - 1, val - 1)].time_s;
    } else {
      app.replayOffsetSec = 0;
    }
  });

  // Calibration controls
  el('btn-cal-start').addEventListener('click', () => {
    if (['floor', 'sync', 'typing'].includes(app.calPhase)) stopCalibrationCapture();
    else void startCalibrationFlow(false);
  });
  el('btn-cal-skip-sync').addEventListener('click', () => void startCalibrationFlow(true));
  el('btn-cal-save-test').addEventListener('click', () => {
    if (app.calWs?.readyState === WebSocket.OPEN) {
      el('btn-cal-save-test').disabled = true;
      el('cal-status-msg').textContent = 'Saving DAgger weights & refreshing 2D projection…';
      app.calWs.send(JSON.stringify({ type: 'save_dagger' }));
    }
  });
  el('btn-adapt-lora').addEventListener('click', triggerLoraAdaptation);
}

window.addEventListener('DOMContentLoaded', async () => {
  app.scope = new SignalScope(el('wave-canvas'), el('spec-canvas'));
  app.scope.onLevel = db => {
    el('stat-lvl').textContent = db > -90 ? `${db.toFixed(1)} dB` : '−∞ dB';
  };
  app.scope.startLoop();

  app.kbdViz = new KeyboardActivationViz(
    el('keyboard-map-container'),
    el('kbd-history-strip'),
    el('kbd-summary'),
    idx => {
      if (app.mode === 'replay' && app.replayData) {
        app.replayStepIdx = idx;
        el('replay-scrub').value = String(idx + 1);
      }
    },
  );
  app.kbdViz.resetHistory();
  app.embedViz = new EmbeddingViz(el('embed-canvas'), info => {
    if (info.trajPos != null) el('epoch-slider').value = String(info.trajPos);
    const sepStr = info.clusterSep != null ? ` · sep ${Number(info.clusterSep).toFixed(2)}` : '';
    if (info.mode === 'live_update' && info.step != null) {
      el('epoch-readout').textContent = `Step #${info.step} (${info.nPoints}p)`;
    } else if (info.epoch != null) {
      const pct = info.valTop1 != null ? ` · ${(info.valTop1 * 100).toFixed(1)}%` : '';
      el('epoch-readout').textContent = `Ep ${info.epoch}${pct}`;
    } else {
      el('epoch-readout').textContent = `${info.nPoints || 0} pts${sepStr}`;
    }
    if (info.valTop1 != null) {
      el('embed-val-acc').textContent = `${(info.valTop1 * 100).toFixed(1)}%`;
    }
    if (info.clusterSep != null) {
      const sepStr = Number(info.clusterSep).toFixed(3);
      el('embed-sep').textContent = sepStr;
      if (el('tel-sep')) el('tel-sep').textContent = sepStr;
    }
    if (info.roomValTop1 != null && info.roomValN > 0) {
      el('embed-room-chip').hidden = false;
      el('embed-room-acc').textContent = `${(info.roomValTop1 * 100).toFixed(1)}% (n=${info.roomValN})`;
    }
  });

  wireEvents();
  await fetchStatusAndInit();
});
