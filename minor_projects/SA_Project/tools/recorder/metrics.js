import { codeToChar } from './wordlists.js';

function clampSample(sample, totalSamples) {
  return Math.max(0, Math.min(totalSamples, Math.round(sample)));
}

function roundSec(sampleIndex, sampleRate) {
  if (!sampleRate) return 0;
  return Number((sampleIndex / sampleRate).toFixed(6));
}

export function interpolateSampleIndex(perfMs, anchors, sampleRate, totalSamples) {
  if (!anchors || !anchors.length) return 0;
  if (perfMs <= anchors[0].perf_ms) {
    const sample = anchors[0].sample_index + ((perfMs - anchors[0].perf_ms) * sampleRate) / 1000;
    return clampSample(sample, totalSamples);
  }
  const last = anchors[anchors.length - 1];
  if (perfMs >= last.perf_ms) {
    const sample = last.sample_index + ((perfMs - last.perf_ms) * sampleRate) / 1000;
    return clampSample(sample, totalSamples);
  }
  let lo = 0;
  let hi = anchors.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (anchors[mid].perf_ms <= perfMs) lo = mid;
    else hi = mid;
  }
  const a = anchors[lo];
  const b = anchors[hi];
  const dt = b.perf_ms - a.perf_ms;
  if (dt <= 0) return clampSample(a.sample_index, totalSamples);
  const ratio = (perfMs - a.perf_ms) / dt;
  const sample = a.sample_index + ratio * (b.sample_index - a.sample_index);
  return clampSample(sample, totalSamples);
}

export function realignTimeline({
  events = [],
  pauses = [],
  calibration = null,
  anchors = [],
  sampleRate,
  totalSamples,
}) {
  for (const ev of events) {
    const sampleIndex = interpolateSampleIndex(ev.perf_ms, anchors, sampleRate, totalSamples);
    ev.sample_index = sampleIndex;
    ev.audio_time_sec = roundSec(sampleIndex, sampleRate);
  }
  for (const pause of pauses) {
    pause.start_sample = interpolateSampleIndex(pause.start_perf_ms, anchors, sampleRate, totalSamples);
    pause.end_sample = interpolateSampleIndex(pause.end_perf_ms, anchors, sampleRate, totalSamples);
    pause.start_audio_sec = roundSec(pause.start_sample, sampleRate);
    pause.end_audio_sec = roundSec(pause.end_sample, sampleRate);
  }
  if (calibration?.room_silence) {
    const rs = calibration.room_silence;
    if (typeof rs.start_perf_ms === 'number') {
      rs.start_sample = interpolateSampleIndex(rs.start_perf_ms, anchors, sampleRate, totalSamples);
      rs.start_audio_sec = roundSec(rs.start_sample, sampleRate);
    }
    if (typeof rs.end_perf_ms === 'number') {
      rs.end_sample = interpolateSampleIndex(rs.end_perf_ms, anchors, sampleRate, totalSamples);
      rs.end_audio_sec = roundSec(rs.end_sample, sampleRate);
    }
  }
}

function median(sorted) {
  if (!sorted.length) return 0;
  const mid = Math.floor(sorted.length / 2);
  if (sorted.length % 2 === 1) return sorted[mid];
  return Number(((sorted[mid - 1] + sorted[mid]) / 2).toFixed(1));
}

export function computeSessionSummary({ events = [], targetKeys = [], quota = 25 }) {
  const targetSet = new Set(targetKeys);
  const countsByKey = {};
  for (const k of targetKeys) countsByKey[k] = 0;

  const typingEvents = events.filter(e => e.phase === 'typing');
  let totalTypingKeydowns = 0;
  let matchedTypingKeydowns = 0;

  for (const ev of typingEvents) {
    if (ev.type !== 'keydown') continue;
    totalTypingKeydowns++;
    if (ev.matched) matchedTypingKeydowns++;
    const ch = codeToChar(ev.actual_code || ev.code);
    if (ch && targetSet.has(ch)) {
      countsByKey[ch] += 1;
    }
  }

  let targetKeydowns = 0;
  let cleanTargetKeydowns = 0;

  for (let i = 0; i < typingEvents.length; i++) {
    const ev = typingEvents[i];
    if (ev.type !== 'keydown') continue;
    const evCode = ev.actual_code || ev.code;
    const ch = codeToChar(evCode);
    if (!ch || !targetSet.has(ch)) continue;

    targetKeydowns++;
    const prevOk = i === 0 || (ev.perf_ms - typingEvents[i - 1].perf_ms) >= 150;
    let nextOk = true;
    for (let j = i + 1; j < typingEvents.length; j++) {
      const nxt = typingEvents[j];
      const nxtCode = nxt.actual_code || nxt.code;
      // Ignore this key's own release; check next keydown or any other key's keyup
      if (nxt.type === 'keyup' && nxtCode === evCode) continue;
      nextOk = (nxt.perf_ms - ev.perf_ms) >= 150;
      break;
    }
    if (prevOk && nextOk) cleanTargetKeydowns++;
  }

  const values = Object.values(countsByKey).sort((a, b) => a - b);
  const keysAtQuota = values.filter(v => v >= quota).length;
  const syncTaps = events.filter(
    e => e.phase === 'sync_calibration' && e.type === 'keydown' && e.code === 'Space',
  ).length;

  return {
    target_keys_count: targetKeys.length,
    keys_at_quota: keysAtQuota,
    min_key_count: values.length ? values[0] : 0,
    median_key_count: median(values),
    max_key_count: values.length ? values[values.length - 1] : 0,
    total_typing_keydowns: totalTypingKeydowns,
    matched_typing_keydowns: matchedTypingKeydowns,
    sync_taps_recorded: syncTaps,
    clean_gap_150ms_pct: targetKeydowns
      ? Number(((cleanTargetKeydowns / targetKeydowns) * 100).toFixed(1))
      : 0,
    counts_by_key: countsByKey,
  };
}
