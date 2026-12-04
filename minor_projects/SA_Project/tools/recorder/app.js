import {
  ALL_36,
  DIGITS,
  LETTERS,
  charToCode,
  codeToChar,
  generatePrompt,
  getTargetKeys,
} from './wordlists.js';
import {
  computeSessionSummary,
  interpolateSampleIndex,
  realignTimeline,
} from './metrics.js';
import { encodeBlock, makeWav, makeZip } from './wav-zip.js';

const el = id => document.getElementById(id);
const media = navigator.mediaDevices;
const canvas = el('wave');
const pen = canvas.getContext('2d');

const HEATMAP_ROWS = [
  DIGITS.slice(1).concat(['0']),
  ['q', 'w', 'e', 'r', 't', 'y', 'u', 'i', 'o', 'p'],
  ['a', 's', 'd', 'f', 'g', 'h', 'j', 'k', 'l'],
  ['z', 'x', 'c', 'v', 'b', 'n', 'm'],
];

const FLAGS = [
  ['echoCancellation', 'Echo cancellation'],
  ['noiseSuppression', 'Noise suppression'],
  ['autoGainControl', 'Auto gain'],
];

const SUITE_STEPS = [
  {
    id: 'support',
    role: 'support',
    mode: '36-key',
    quota: 25,
    targetWords: null,
    note: 'Step 1 / 3 (Support): Type naturally until all 36 keys reach 25, then click Finish & save step 1.',
    readyBtn: 'Start Step 1: Support (×25)',
    activeBtn: 'Finish & save Step 1',
  },
  {
    id: 'query',
    role: 'query',
    mode: '36-key',
    quota: 15,
    targetWords: null,
    note: 'Step 1 saved. Pause ~30 s or slightly shift the laptop for a disjoint session, then click Start Step 2.',
    readyBtn: 'Start Step 2: Query (×15)',
    activeBtn: 'Finish & save Step 2',
  },
  {
    id: 'monkeytype',
    role: 'monkeytype',
    mode: 'text',
    quota: 1,
    targetWords: 60,
    note: 'Step 2 saved. Now type 60 natural English words at your normal pace for end-to-end text decoding.',
    readyBtn: 'Start Step 3: Monkeytype (60 words)',
    activeBtn: 'Finish & save Step 3',
  },
];

let state = 'idle';
let input = null;
let take = null;
let result = null;
let animation = 0;
let heldPeak = 0;
let peakTime = 0;
let flushAck = null;
let previewVersion = 0;
let suiteIndex = 0;
let suiteFinished = false;
const suiteBundles = [];
const keyCells = new Map();

function isSuiteMode() {
  return el('workflow').value === 'suite';
}

function renderSuiteBar() {
  const activeSuite = isSuiteMode();
  el('suite-bar').hidden = !activeSuite;
  if (!activeSuite) return;

  const stepEls = Array.from(el('suite-steps').children);
  stepEls.forEach((node, idx) => {
    node.classList.toggle('done', suiteFinished || idx < suiteIndex);
    node.classList.toggle('active', !suiteFinished && idx === suiteIndex);
  });

  const btn = el('suite-next');
  const note = el('suite-note');
  if (suiteFinished) {
    btn.disabled = true;
    btn.textContent = 'All 3 takes complete';
    note.textContent = 'All 3 takes are saved. Check your Downloads folder or re-download any ZIP below.';
  } else {
    const step = SUITE_STEPS[suiteIndex];
    const isActiveTake = ['room_silence', 'sync_calibration', 'recording', 'paused'].includes(state);
    if (!input) {
      btn.disabled = true;
      btn.textContent = 'Enable mic to begin';
      note.textContent = 'Click Enable microphone on the right, verify DSP badges are off, then start Step 1.';
    } else if (isActiveTake) {
      btn.disabled = false;
      btn.textContent = step.activeBtn;
      note.textContent = step.note;
    } else {
      btn.disabled = state !== 'ready';
      btn.textContent = step.readyBtn;
      note.textContent = step.note;
    }
  }

  const dlRoot = el('suite-downloads');
  dlRoot.hidden = suiteBundles.length === 0;
  dlRoot.replaceChildren(
    ...suiteBundles.map(item => {
      const a = document.createElement('a');
      a.href = item.url;
      a.download = item.filename;
      a.textContent = '↓ ' + item.label + ' (' + item.filename + ')';
      return a;
    }),
  );
}

function applySuiteStep(idx) {
  const step = SUITE_STEPS[idx];
  el('role').value = step.role;
  el('mode').value = step.mode;
  el('quota-custom').hidden = true;
  if ([25, 15, 5].includes(step.quota)) {
    el('quota-preset').value = String(step.quota);
  } else {
    el('quota-preset').value = 'custom';
    el('quota-custom').value = String(step.quota);
  }
  renderHeatmap();
  renderSuiteBar();
}

function message(text) {
  el('message').textContent = text;
}

function getSelectedQuota() {
  const preset = el('quota-preset').value;
  if (preset !== 'custom') return Number(preset);
  const raw = Math.round(Number(el('quota-custom').value) || 25);
  return Math.max(1, Math.min(100, raw));
}

function getPreviewCounts() {
  const counts = {};
  for (const k of ALL_36) counts[k] = 0;
  return counts;
}

function buildHeatmap() {
  const root = el('heatmap');
  root.replaceChildren();
  keyCells.clear();
  HEATMAP_ROWS.forEach((rowKeys, rowIdx) => {
    const row = document.createElement('div');
    row.className = 'hm-row r' + rowIdx;
    for (const k of rowKeys) {
      const cell = document.createElement('div');
      cell.className = 'key-cell';
      const label = document.createElement('strong');
      label.textContent = k;
      const count = document.createElement('span');
      count.textContent = '0';
      cell.append(label, count);
      keyCells.set(k, { cell, count });
      row.append(cell);
    }
    root.append(row);
  });
}

function renderHeatmap() {
  const mode = take ? take.session.mode : el('mode').value;
  const quota = take ? take.session.quota_per_key : getSelectedQuota();
  const targetKeys = take ? take.targetKeys : getTargetKeys(mode);
  const targetSet = new Set(targetKeys);
  const counts = take ? take.counts : getPreviewCounts();

  let atQuota = 0;
  for (const [k, { cell, count }] of keyCells) {
    const val = counts[k] || 0;
    const isTarget = targetSet.has(k);
    count.textContent = isTarget ? val + '/' + quota : '—';
    cell.classList.remove('inactive', 'empty', 'partial', 'complete');
    if (!isTarget) {
      cell.classList.add('inactive');
    } else if (val >= quota) {
      cell.classList.add('complete');
      atQuota++;
    } else if (val > 0) {
      cell.classList.add('partial');
    } else {
      cell.classList.add('empty');
    }
  }
  if (mode === 'text') {
    const targetWords = take ? take.targetWords : 60;
    const doneWords = take ? countCompletedWords(take) : 0;
    el('progress').textContent = doneWords + ' / ' + targetWords + ' words';
    el('quota-banner').hidden = !(take && doneWords >= targetWords);
    return;
  }
  el('progress').textContent = atQuota + ' / ' + targetKeys.length + ' keys at quota';
  el('quota-banner').hidden = !(take && atQuota === targetKeys.length);
}

function countCompletedWords(activeTake) {
  if (!activeTake) return 0;
  let total = activeTake.completedWords || 0;
  if (activeTake.currentPrompt) {
    const typedPrefix = activeTake.currentPrompt.text.slice(0, activeTake.cursor);
    const spaces = (typedPrefix.match(/ /g) || []).length;
    total += spaces;
  }
  return total;
}

function controls(next) {
  state = next;
  const isCalibrating = next === 'room_silence' || next === 'sync_calibration';
  const active = isCalibrating || next === 'recording' || next === 'paused';

  el('fields').disabled = !['idle', 'ready'].includes(next);
  el('connect').disabled = el('fields').disabled;
  el('connect').textContent = input ? 'Disconnect microphone' : 'Enable microphone';
  el('record').disabled = !active && next !== 'ready';
  el('record-label').textContent = active ? 'Finish & review' : 'Start recording';

  el('pause').hidden = !(next === 'recording' || next === 'paused');
  el('pause').textContent = next === 'paused' ? 'Resume typing' : 'Pause typing';

  el('calibration-box').hidden = !isCalibrating;
  el('stage').classList.toggle('inactive', next !== 'recording');
  updateFocusIndicator();

  const labels = {
    idle: 'Offline',
    connecting: 'Connecting',
    ready: 'Monitoring',
    room_silence: 'Calibrating',
    sync_calibration: 'Calibrating',
    recording: 'Recording',
    paused: 'Paused',
    finishing: 'Finishing',
  };
  el('signal-state').textContent = labels[next];
  el('signal-state').classList.toggle('live', active || next === 'ready');
  renderSuiteBar();
}

function updateFocusIndicator() {
  const focused = document.activeElement === el('stage');
  const showBlur = state === 'recording' && !focused;
  el('stage').classList.toggle('blurred', showBlur);
  el('focus-note').hidden = !showBlur;
}

function draw(samples) {
  const rect = canvas.getBoundingClientRect();
  const width = Math.max(1, Math.round(rect.width * devicePixelRatio));
  const height = Math.max(1, Math.round(rect.height * devicePixelRatio));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  pen.clearRect(0, 0, width, height);
  pen.strokeStyle = '#c9ec85';
  pen.lineWidth = devicePixelRatio;
  pen.beginPath();
  const count = samples?.length || 2;
  for (let i = 0; i < count; i++) {
    const x = (i * width) / (count - 1);
    const y = (height * (1 - (samples?.[i] || 0))) / 2;
    if (i === 0) pen.moveTo(x, y);
    else pen.lineTo(x, y);
  }
  pen.stroke();
}

function durationLabel(frames, rate) {
  const seconds = Math.floor(frames / rate);
  return [Math.floor(seconds / 60), seconds % 60].map(n => String(n).padStart(2, '0')).join(':');
}

function db(value) {
  return value > 0 ? (20 * Math.log10(value)).toFixed(1) + ' dBFS' : '−∞ dBFS';
}

function meter(now) {
  if (!input) return;
  const { analyser, samples } = input;
  analyser.getFloatTimeDomainData(samples);
  let squares = 0;
  let peak = 0;
  for (const sample of samples) {
    squares += sample * sample;
    peak = Math.max(peak, Math.abs(sample));
  }
  if (peak >= heldPeak || now - peakTime > 1000) {
    heldPeak = peak;
    peakTime = now;
  }
  el('rms').textContent = db(Math.sqrt(squares / samples.length));
  el('peak').textContent = db(heldPeak);
  if (take) {
    el('clips').textContent = String(take.clips);
    el('duration').textContent = durationLabel(take.frames, take.rate);
  }
  draw(samples);
  animation = requestAnimationFrame(meter);
}

function showSettings(settings, rate) {
  const pills = el('pills');
  pills.replaceChildren();
  for (const [key, label] of FLAGS) {
    const val = settings[key];
    const pill = document.createElement('span');
    pill.textContent = label + ' ' + (val === undefined ? '?' : val ? 'on' : 'off');
    if (val === false) pill.className = 'pill-ok';
    else if (val === true) pill.className = 'pill-warn';
    pills.append(pill);
  }
  const ratePill = document.createElement('span');
  ratePill.textContent = (rate / 1000).toFixed(1).replace(/\.0$/, '') + ' kHz';
  ratePill.className = rate >= 32000 ? 'pill-ok' : 'pill-warn';
  pills.append(ratePill);

  const warnings = [];
  if (FLAGS.some(([key]) => settings[key] === true)) {
    warnings.push('Browser audio processing is still active (clicks may be suppressed).');
  }
  if (rate < 32000 || (settings.sampleRate && settings.sampleRate < 32000)) {
    warnings.push('Input or WAV sample rate is below 32 kHz.');
  }
  el('warning').textContent = warnings.join(' ');
  el('warning').hidden = !warnings.length;
}

async function refreshDevices(preferred = el('mic').value) {
  const generation = ++previewVersion;
  try {
    const devices = await media.enumerateDevices();
    if (generation !== previewVersion) return;
    const options = [new Option('System default', '')];
    for (const device of devices.filter(d => d.kind === 'audioinput' && d.deviceId)) {
      options.push(new Option(device.label || 'Microphone ' + options.length, device.deviceId));
    }
    el('mic').replaceChildren(...options);
    if (options.some(option => option.value === preferred)) el('mic').value = preferred;
  } catch {
    /* Hidden device list still permits requesting the system default. */
  }
}

function releaseInput() {
  const old = input;
  input = null;
  cancelAnimationFrame(animation);
  if (old) {
    old.node.port.close();
    old.stream.getTracks().forEach(track => track.stop());
    void old.context.close().catch(() => {});
  }
  heldPeak = 0;
  el('pills').replaceChildren();
  el('warning').hidden = true;
  el('rms').textContent = el('peak').textContent = '—';
  draw(null);
}

async function connect() {
  controls('connecting');
  message('Waiting for microphone access…');
  let stream;
  let context;
  try {
    context = new AudioContext();
    const resumed = context.resume();
    resumed.catch(() => {});
    const deviceId = el('mic').value;
    stream = await media.getUserMedia({
      audio: {
        ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
        channelCount: 1,
        sampleRate: { ideal: 48000 },
        echoCancellation: false,
        noiseSuppression: false,
        autoGainControl: false,
      },
    });
    await resumed;
    await context.audioWorklet.addModule(new URL('./recorder-worklet.js', import.meta.url));
    const track = stream.getAudioTracks()[0];
    const source = context.createMediaStreamSource(stream);
    const analyser = context.createAnalyser();
    analyser.fftSize = 2048;
    const node = new AudioWorkletNode(context, 'session-recorder', {
      channelCount: 1,
      channelCountMode: 'explicit',
      outputChannelCount: [1],
    });
    source.connect(analyser);
    source.connect(node).connect(context.destination);
    input = {
      stream,
      track,
      source,
      context,
      analyser,
      node,
      samples: new Float32Array(analyser.fftSize),
    };

    const interrupt = reason => {
      if (input?.node !== node) return;
      if (take) void finish(reason);
      else {
        releaseInput();
        controls('idle');
        message(reason);
      }
    };
    node.onprocessorerror = () => interrupt('Audio processing stopped unexpectedly.');
    track.onended = () => interrupt('The microphone disconnected.');
    track.onmute = () => interrupt('The microphone was muted by the system.');
    context.onstatechange = () => {
      if (context.state !== 'running') interrupt('The browser interrupted the audio input.');
    };

    node.port.onmessage = ({ data }) => {
      if (!data || typeof data !== 'object') return;
      if (data.type === 'started') {
        if (take) take.anchors.push({ sample_index: 0, perf_ms: performance.now() });
        return;
      }
      if (data.type === 'stopped') {
        flushAck?.();
        return;
      }
      if (data.type === 'block' && take) {
        const { bytes, clipped } = encodeBlock(data.samples);
        take.blocks.push(bytes);
        take.frames += data.samples.length;
        take.clips += clipped;
        take.anchors.push({ sample_index: data.end_sample, perf_ms: performance.now() });
      }
    };

    showSettings(track.getSettings(), context.sampleRate);
    controls('ready');
    message('Listening to ' + (track.label || 'the selected input') + '. Verify DSP badges before starting.');
    void refreshDevices(track.getSettings().deviceId || deviceId);
    meter(performance.now());
  } catch (error) {
    if (input) releaseInput();
    else {
      stream?.getTracks().forEach(track => track.stop());
      if (context) void context.close().catch(() => {});
    }
    controls('idle');
    message(
      error.name === 'NotAllowedError'
        ? 'Microphone access was denied. Allow access in your browser and try again.'
        : 'Could not open the microphone. ' + error.message,
    );
  }
}

function estimateSample(perfMs) {
  if (!take) return 0;
  return interpolateSampleIndex(perfMs, take.anchors, take.rate, take.frames);
}

function clearCalibrationTimers() {
  if (!take) return;
  for (const id of take.calTimers) {
    clearTimeout(id);
    clearInterval(id);
  }
  take.calTimers = [];
}

function renderPrompt() {
  if (!take?.currentPrompt) {
    el('prompt').textContent = 'Start recording to begin calibration and adaptive prompts.';
    el('passage-no').textContent = 'Ready';
    return;
  }
  const { text, prompt_id } = take.currentPrompt;
  const cursor = take.cursor;
  const chars = Array.from(text, (char, i) => {
    const span = document.createElement('span');
    span.textContent = char;
    if (i < cursor) {
      span.className = take.typed[i]?.matched ? 'done' : 'wrong';
    } else if (i === cursor && state === 'recording') {
      span.className = 'cursor';
    }
    return span;
  });
  el('prompt').replaceChildren(...chars);
  el('passage-no').textContent = 'Prompt ' + String(prompt_id + 1).padStart(2, '0');
}

function pushNextPrompt() {
  const promptId = take.prompts.length;
  const generated = generatePrompt({
    mode: take.session.mode,
    counts: take.counts,
    quota: take.session.quota_per_key,
    recentTokens: take.recentTokens,
    tokenCount: 7,
  });
  const entry = {
    prompt_id: promptId,
    text: generated.text,
    kind: generated.kind,
  };
  take.prompts.push(entry);
  take.currentPrompt = entry;
  take.cursor = 0;
  take.typed = [];
  take.recentTokens = take.recentTokens.concat(generated.tokens).slice(-15);
  renderPrompt();
}

function enterTypingPhase() {
  if (!take) return;
  clearCalibrationTimers();
  controls('recording');
  pushNextPrompt();
  renderHeatmap();
  el('stage').focus();
  updateFocusIndicator();
  message('Recording continuously. Type naturally until every key reaches quota.');
}

function renderSyncDots() {
  const dots = Array.from(el('tap-dots').children);
  const doneCount = take.calibration.sync_taps_completed;
  const readyForNext = performance.now() >= take.syncReadyAt;
  dots.forEach((dot, idx) => {
    dot.classList.toggle('done', idx < doneCount);
    dot.classList.toggle('ready', idx === doneCount && readyForNext);
  });
}

function enterSyncCalibration() {
  if (!take || state !== 'room_silence') return;
  clearCalibrationTimers();
  take.calibration.room_silence.end_perf_ms = performance.now();
  controls('sync_calibration');
  el('cal-title').textContent = 'Latency sync calibration';
  el('cal-badge').textContent = 'Step 2 / 2';
  el('cal-instructions').textContent = 'Tap Space 5 times with ~1 second pauses between taps.';
  el('cal-fill').style.width = '0%';
  el('tap-dots').hidden = false;
  take.syncReadyAt = performance.now() + 250;
  renderSyncDots();
  message('Calibration step 2: tap Space 5 times with brief pauses.');

  const gatePoller = setInterval(() => {
    if (state !== 'sync_calibration' || !take) {
      clearInterval(gatePoller);
      return;
    }
    renderSyncDots();
  }, 80);
  take.calTimers.push(gatePoller);
}

function start() {
  el('review').hidden = true;
  el('pace-hint').hidden = true;
  el('quota-banner').hidden = true;

  const mode = el('mode').value;
  const quota = getSelectedQuota();
  const targetKeys = getTargetKeys(mode);
  const counts = {};
  for (const k of ALL_36) counts[k] = 0;

  const nowPerf = performance.now();
  take = {
    session: {
      session_id: crypto.randomUUID(),
      device_id: el('device').value.trim() || 'unnamed',
      session_type: el('role').value,
      mode,
      quota_per_key: quota,
      room_note: el('room').value.trim(),
      started_iso: new Date().toISOString(),
      user_agent: navigator.userAgent,
    },
    rate: input.context.sampleRate,
    settings: input.track.getSettings(),
    label: input.track.label,
    blocks: [],
    frames: 0,
    clips: 0,
    anchors: [{ sample_index: 0, perf_ms: nowPerf }],
    pauses: [],
    openPause: null,
    prompts: [],
    currentPrompt: null,
    cursor: 0,
    typed: [],
    completedWords: 0,
    targetWords: mode === 'text' ? (isSuiteMode() ? SUITE_STEPS[suiteIndex].targetWords : 60) : null,
    events: [],
    counts,
    targetKeys,
    targetSet: new Set(targetKeys),
    recentTokens: [],
    recentKeydownGaps: [],
    lastKeydownPerf: null,
    activeDownMeta: new Map(),
    calibration: {
      room_silence: {
        target_sec: 3,
        start_perf_ms: nowPerf,
        end_perf_ms: null,
        start_sample: 0,
        end_sample: null,
      },
      sync_taps_target: 5,
      sync_taps_completed: 0,
    },
    syncReadyAt: 0,
    syncFinishTimer: null,
    calTimers: [],
  };

  input.node.port.postMessage('start');
  controls('room_silence');
  el('record').blur();
  renderHeatmap();
  el('prompt').textContent = 'Calibrating microphone baseline and sync offset…';
  el('passage-no').textContent = 'Calibration';
  el('cal-title').textContent = 'Room silence baseline';
  el('cal-badge').textContent = 'Step 1 / 2';
  el('tap-dots').hidden = true;
  el('cal-fill').style.width = '0%';
  el('cal-instructions').textContent = 'Hands off the laptop for 3 seconds to capture the room noise floor.';
  message('Recording started. Hold still for 3 seconds of room silence.');

  const silenceStart = nowPerf;
  const silenceMs = 3000;
  const timer = setInterval(() => {
    if (!take || state !== 'room_silence') {
      clearInterval(timer);
      return;
    }
    const elapsed = performance.now() - silenceStart;
    const pct = Math.min(100, (elapsed / silenceMs) * 100);
    el('cal-fill').style.width = pct.toFixed(1) + '%';
    const rem = Math.max(0, (silenceMs - elapsed) / 1000).toFixed(1);
    el('cal-instructions').textContent = 'Hands off the laptop for ' + rem + ' s to capture the room noise floor.';
    if (elapsed >= silenceMs) {
      clearInterval(timer);
      enterSyncCalibration();
    }
  }, 50);
  take.calTimers.push(timer);
}

function updatePaceHint(gapMs) {
  if (gapMs === null) return;
  take.recentKeydownGaps.push(gapMs);
  if (take.recentKeydownGaps.length > 5) take.recentKeydownGaps.shift();
  if (take.recentKeydownGaps.length < 5) {
    el('pace-hint').hidden = true;
    return;
  }
  const sorted = [...take.recentKeydownGaps].sort((a, b) => a - b);
  const medianGap = sorted[2];
  el('pace-hint').hidden = medianGap >= 100;
}

function pushEvent({
  type,
  phase,
  code,
  key,
  perfMs,
  expectedCode,
  actualCode,
  matched,
  promptId,
  charIndex,
  prevKeydownGapMs,
}) {
  const sampleIndex = estimateSample(perfMs);
  take.events.push({
    type,
    phase,
    code,
    key,
    perf_ms: Number(perfMs.toFixed(3)),
    sample_index: sampleIndex,
    audio_time_sec: Number((sampleIndex / take.rate).toFixed(6)),
    expected_code: expectedCode,
    actual_code: actualCode,
    matched,
    prompt_id: promptId,
    char_index: charIndex,
    prev_keydown_gap_ms: prevKeydownGapMs,
  });
}

function handleKeyEvent(event, type) {
  if (!take) return;
  if (event.repeat) return;
  if (event.metaKey || event.ctrlKey || event.altKey) return;
  if (state !== 'room_silence' && state !== 'sync_calibration' && state !== 'recording') return;

  const activeTag = document.activeElement?.tagName;
  if (state === 'recording' && ['BUTTON', 'A', 'SELECT', 'INPUT'].includes(activeTag)) return;

  const perfMs = performance.now();
  const code = event.code;
  const key = event.key;

  if (code === 'Space' || code === 'Backspace') {
    event.preventDefault();
  }

  if (state === 'room_silence') {
    const prevGap = type === 'keydown' && take.lastKeydownPerf !== null
      ? Number((perfMs - take.lastKeydownPerf).toFixed(2))
      : null;
    if (type === 'keydown') take.lastKeydownPerf = perfMs;
    pushEvent({
      type,
      phase: 'room_silence',
      code,
      key,
      perfMs,
      expectedCode: null,
      actualCode: code,
      matched: false,
      promptId: null,
      charIndex: null,
      prevKeydownGapMs: prevGap,
    });
    return;
  }

  if (state === 'sync_calibration') {
    if (type === 'keydown') {
      const prevGap = take.lastKeydownPerf !== null
        ? Number((perfMs - take.lastKeydownPerf).toFixed(2))
        : null;
      take.lastKeydownPerf = perfMs;
      const isValidTap =
        code === 'Space' &&
        perfMs >= take.syncReadyAt &&
        take.calibration.sync_taps_completed < take.calibration.sync_taps_target;

      if (isValidTap) {
        take.calibration.sync_taps_completed += 1;
        take.syncReadyAt = perfMs + 850;
        const done = take.calibration.sync_taps_completed;
        el('cal-fill').style.width = ((done / 5) * 100).toFixed(0) + '%';
        renderSyncDots();
        if (done < 5) {
          el('cal-instructions').textContent = 'Wait ~1 second, then tap Space (' + done + ' / 5 complete).';
        } else {
          el('cal-instructions').textContent = '5 / 5 taps captured. Starting typing session…';
          take.syncFinishTimer = setTimeout(() => {
            if (state === 'sync_calibration') enterTypingPhase();
          }, 400);
          take.calTimers.push(take.syncFinishTimer);
        }
      } else if (code === 'Space' && perfMs < take.syncReadyAt) {
        el('cal-instructions').textContent = 'Wait ~1 second between Space taps so peaks stay isolated.';
      }

      take.activeDownMeta.set(code, {
        expectedCode: 'Space',
        matched: isValidTap,
        promptId: null,
        charIndex: null,
      });
      pushEvent({
        type: 'keydown',
        phase: 'sync_calibration',
        code,
        key,
        perfMs,
        expectedCode: 'Space',
        actualCode: code,
        matched: isValidTap,
        promptId: null,
        charIndex: null,
        prevKeydownGapMs: prevGap,
      });
    } else {
      const meta = take.activeDownMeta.get(code) || {
        expectedCode: 'Space',
        matched: code === 'Space',
        promptId: null,
        charIndex: null,
      };
      take.activeDownMeta.delete(code);
      pushEvent({
        type: 'keyup',
        phase: 'sync_calibration',
        code,
        key,
        perfMs,
        expectedCode: meta.expectedCode,
        actualCode: code,
        matched: meta.matched,
        promptId: meta.promptId,
        charIndex: meta.charIndex,
        prevKeydownGapMs: null,
      });
      if (
        code === 'Space' &&
        take.calibration.sync_taps_completed >= take.calibration.sync_taps_target
      ) {
        enterTypingPhase();
      }
    }
    return;
  }

  // Typing phase
  if (document.activeElement !== el('stage')) {
    el('stage').focus();
    updateFocusIndicator();
  }

  if (type === 'keyup') {
    const meta = take.activeDownMeta.get(code) || {
      expectedCode: null,
      matched: false,
      promptId: take.currentPrompt?.prompt_id ?? null,
      charIndex: null,
    };
    take.activeDownMeta.delete(code);
    pushEvent({
      type: 'keyup',
      phase: 'typing',
      code,
      key,
      perfMs,
      expectedCode: meta.expectedCode,
      actualCode: code,
      matched: meta.matched,
      promptId: meta.promptId,
      charIndex: meta.charIndex,
      prevKeydownGapMs: null,
    });
    return;
  }

  // keydown in typing phase
  const prevGap = take.lastKeydownPerf !== null
    ? Number((perfMs - take.lastKeydownPerf).toFixed(2))
    : null;
  take.lastKeydownPerf = perfMs;

  const prompt = take.currentPrompt;
  const charIndex = take.cursor;
  const expectedChar = prompt.text[charIndex];
  const expectedCode = charToCode(expectedChar);
  const actualChar = codeToChar(code);
  const matched = code === expectedCode;

  take.activeDownMeta.set(code, {
    expectedCode,
    matched,
    promptId: prompt.prompt_id,
    charIndex,
  });

  pushEvent({
    type: 'keydown',
    phase: 'typing',
    code,
    key,
    perfMs,
    expectedCode,
    actualCode: code,
    matched,
    promptId: prompt.prompt_id,
    charIndex,
    prevKeydownGapMs: prevGap,
  });

  if (code === 'Backspace') {
    if (take.cursor > 0) {
      take.cursor -= 1;
      take.typed.pop();
      renderPrompt();
    }
    return;
  }

  if (actualChar !== null) {
    if (take.targetSet.has(actualChar)) {
      take.counts[actualChar] += 1;
    }
    updatePaceHint(prevGap);
    take.typed.push({ expectedCode, matched });
    take.cursor += 1;
    if (take.cursor >= prompt.text.length) {
      if (take.session.mode === 'text') {
        take.completedWords += prompt.text.split(' ').length;
      }
      pushNextPrompt();
    } else {
      renderPrompt();
    }
    renderHeatmap();
  }
}

function showReview(wav, report) {
  if (result) {
    URL.revokeObjectURL(el('wav').href);
    URL.revokeObjectURL(el('json').href);
  }
  const json = new Blob([JSON.stringify(report, null, 2)], { type: 'application/json' });
  result = { wav, json, session: report.session };
  el('wav').href = URL.createObjectURL(wav);
  el('json').href = URL.createObjectURL(json);
  el('playback').src = el('wav').href;

  const { audio, summary } = report;
  const values = [
    ['Duration', audio.duration_sec.toFixed(2) + ' s'],
    ['Sample rate', audio.sample_rate + ' Hz'],
    ['Mono frames', audio.total_samples],
    ['Clipped samples', audio.clip_count],
    ['Sync taps', summary.sync_taps_recorded + ' / 5'],
    ['Keys at quota', summary.keys_at_quota + ' / ' + summary.target_keys_count],
    ['Key count min / med / max', `${summary.min_key_count} / ${summary.median_key_count} / ${summary.max_key_count}`],
    ['Clean gap ≥ 150 ms', summary.clean_gap_150ms_pct.toFixed(1) + ' %'],
    ['Logged events (down+up)', report.events.length],
  ];
  el('stats').replaceChildren();
  for (const [label, value] of values) {
    const term = document.createElement('dt');
    const detail = document.createElement('dd');
    term.textContent = label;
    detail.textContent = value;
    el('stats').append(term, detail);
  }
  el('review').hidden = false;
  el('review-title').focus();
}

function buildZipFilename(session) {
  const stamp = session.started_iso.replace(/[-:]/g, '').replace('T', '_').slice(0, 15);
  const safeDevice = session.device_id.replace(/[^\w-]/g, '_');
  const safeMode = session.mode.replace(/[^\w-]/g, '_');
  return `session_${safeDevice}_${session.session_type}_${safeMode}_${stamp}.zip`;
}

function triggerDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  return url;
}

async function finish(reason = '') {
  if (state === 'finishing' || !take) return;
  controls('finishing');
  clearCalibrationTimers();

  if (take.openPause) {
    const endPerf = performance.now();
    take.openPause.end_perf_ms = Number(endPerf.toFixed(3));
    take.pauses.push(take.openPause);
    take.openPause = null;
  }

  const flushed = await new Promise(resolve => {
    const timeout = setTimeout(() => resolve(false), 1500);
    flushAck = () => {
      clearTimeout(timeout);
      resolve(true);
    };
    input.node.port.postMessage('stop');
  });
  flushAck = null;

  const finished = take;
  take = null;
  const suiteRun = isSuiteMode();
  const hasMoreSuiteSteps = suiteRun && !reason && suiteIndex < SUITE_STEPS.length - 1;

  if (!flushed) reason = [reason, 'The final audio block could not be confirmed.'].filter(Boolean).join(' ');
  if (!finished.frames) {
    releaseInput();
    controls('idle');
    el('review').hidden = !result;
    message((reason + ' No audio samples were received. Reconnect the microphone and retry.').trim());
    return;
  }

  if (hasMoreSuiteSteps) {
    // Keep microphone stream + AudioWorkletNode alive for the next step without re-prompting.
    controls('ready');
  } else {
    releaseInput();
    controls('idle');
  }

  const { session, rate, frames, clips, blocks, anchors, pauses, prompts, events, calibration, targetKeys } = finished;
  session.ended_iso = new Date().toISOString();

  realignTimeline({
    events,
    pauses,
    calibration,
    anchors,
    sampleRate: rate,
    totalSamples: frames,
  });

  const summary = computeSessionSummary({
    events,
    targetKeys,
    quota: session.quota_per_key,
  });

  const report = {
    schema_version: '1.0',
    session,
    audio: {
      channels: 1,
      bit_depth: 16,
      sample_rate: rate,
      total_samples: frames,
      duration_sec: Number((frames / rate).toFixed(6)),
      clip_count: clips,
      track_label: finished.label,
      track_settings: finished.settings,
      interruption: reason || null,
    },
    calibration,
    clock_sync_anchors: anchors.map(a => ({
      sample_index: a.sample_index,
      perf_ms: Number(a.perf_ms.toFixed(3)),
    })),
    pauses,
    prompts,
    events,
    summary,
  };

  el('duration').textContent = durationLabel(frames, rate);
  el('clips').textContent = String(clips);
  el('pace-hint').hidden = true;
  renderPrompt();
  renderHeatmap();
  const wavBlob = makeWav(blocks, frames, rate);
  showReview(wavBlob, report);

  if (suiteRun && !reason) {
    try {
      const zip = await makeZip([['audio.wav', wavBlob], ['events.json', result.json]]);
      const filename = buildZipFilename(session);
      const url = triggerDownload(zip, filename);
      suiteBundles.push({ label: SUITE_STEPS[suiteIndex].id, filename, url });
      if (hasMoreSuiteSteps) {
        suiteIndex += 1;
        applySuiteStep(suiteIndex);
        el('suite-next').focus();
        message('Step saved (' + filename + '). Follow the banner instruction for Step ' + (suiteIndex + 1) + '.');
      } else {
        suiteFinished = true;
        renderSuiteBar();
        message('All 3 suite takes saved! Check Downloads or re-download any ZIP from the top bar.');
      }
      return;
    } catch (error) {
      message('Auto-ZIP failed (' + error.message + '). Use Download ZIP below.');
    }
  }

  message(reason ? reason + ' Review the partial take below.' : 'Session ready. Download the ZIP bundle before closing.');
}

window.addEventListener('keydown', event => handleKeyEvent(event, 'keydown'));
window.addEventListener('keyup', event => handleKeyEvent(event, 'keyup'));

el('stage').addEventListener('focus', updateFocusIndicator);
el('stage').addEventListener('blur', updateFocusIndicator);
el('stage').addEventListener('click', () => {
  if (state === 'recording') el('stage').focus();
});

el('workflow').onchange = () => {
  suiteIndex = 0;
  suiteFinished = false;
  if (isSuiteMode()) applySuiteStep(0);
  else renderSuiteBar();
};
el('suite-next').onclick = () => el('record').click();

el('mode').onchange = () => renderHeatmap();
el('quota-preset').onchange = () => {
  el('quota-custom').hidden = el('quota-preset').value !== 'custom';
  renderHeatmap();
};
el('quota-custom').oninput = () => renderHeatmap();
el('role').onchange = () => {
  if (el('quota-preset').value === 'custom') return;
  const defaults = { support: '25', query: '15', monkeytype: '1', pilot: '5' };
  el('quota-preset').value = defaults[el('role').value] || '25';
  if (el('role').value === 'monkeytype') el('mode').value = 'text';
  renderHeatmap();
};

el('connect').onclick = () => {
  if (!input) {
    void connect();
    return;
  }
  releaseInput();
  controls('idle');
  message('Microphone disconnected.');
};

el('mic').onchange = () => {
  if (state === 'ready') {
    releaseInput();
    void connect();
  }
};

el('record').onclick = () => {
  if (state === 'ready') {
    el('playback').pause();
    start();
  } else {
    void finish();
  }
};

el('pause').onclick = () => {
  if (!take) return;
  const nowPerf = performance.now();
  if (state === 'recording') {
    take.openPause = {
      start_perf_ms: Number(nowPerf.toFixed(3)),
      start_sample: estimateSample(nowPerf),
      end_perf_ms: null,
      end_sample: null,
    };
    controls('paused');
    renderPrompt();
    message('Typing paused. The microphone continues recording.');
  } else if (state === 'paused') {
    if (take.openPause) {
      take.openPause.end_perf_ms = Number(nowPerf.toFixed(3));
      take.openPause.end_sample = estimateSample(nowPerf);
      take.pauses.push(take.openPause);
      take.openPause = null;
    }
    controls('recording');
    renderPrompt();
    el('stage').focus();
    updateFocusIndicator();
    message('Typing resumed.');
  }
};

el('bundle').onclick = async () => {
  const { session, wav, json } = result;
  const button = el('bundle');
  button.disabled = true;
  button.textContent = 'Preparing ZIP…';
  try {
    const zip = await makeZip([['audio.wav', wav], ['events.json', json]]);
    const url = triggerDownload(zip, buildZipFilename(session));
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (error) {
    message('ZIP download failed. Use the WAV and JSON links. ' + error.message);
  } finally {
    button.disabled = false;
    button.textContent = 'Download ZIP';
  }
};

window.addEventListener('pagehide', () => {
  if (take) void finish('The page was closed or hidden by navigation.');
  else if (input) {
    releaseInput();
    controls('idle');
  }
});
window.addEventListener('resize', () => {
  if (!input) draw(null);
});

buildHeatmap();
const urlParams = new URLSearchParams(window.location.search);
if (urlParams.get('device')) {
  el('device').value = urlParams.get('device');
}
if (urlParams.get('suite') === '1') {
  el('workflow').value = 'suite';
  applySuiteStep(0);
} else {
  renderSuiteBar();
  renderHeatmap();
}
renderPrompt();
draw(null);

if (
  !window.isSecureContext ||
  !media?.getUserMedia ||
  !window.AudioWorkletNode ||
  !window.AudioContext ||
  location.protocol === 'file:'
) {
  el('connect').disabled = true;
  message('Open this page on localhost or HTTPS in a browser with microphone and AudioWorklet support.');
} else {
  void refreshDevices();
}
