// 48 kHz raw DSP-off AudioWorklet capture + scrolling waveform & 0..22 kHz spectrogram strip.
// Also supports routing real Replay WAV audio through the exact same live visualizer.

// Exact Viridis-inspired instrument colormap for 0..22 kHz spectrogram (256 RGB entries)
const SPEC_LUT = (() => {
  const stops = [
    [0.0, [9, 13, 20]],
    [0.18, [22, 27, 56]],
    [0.38, [45, 58, 118]],
    [0.56, [33, 128, 139]],
    [0.74, [53, 183, 121]],
    [0.90, [181, 222, 43]],
    [1.0, [253, 231, 37]],
  ];
  const lut = new Uint8ClampedArray(256 * 3);
  for (let i = 0; i < 256; i++) {
    const t = i / 255;
    let s0 = stops[0];
    let s1 = stops[stops.length - 1];
    for (let j = 0; j < stops.length - 1; j++) {
      if (t >= stops[j][0] && t <= stops[j + 1][0]) {
        s0 = stops[j];
        s1 = stops[j + 1];
        break;
      }
    }
    const u = s1[0] === s0[0] ? 0 : (t - s0[0]) / (s1[0] - s0[0]);
    lut[i * 3] = Math.round(s0[1][0] + u * (s1[1][0] - s0[1][0]));
    lut[i * 3 + 1] = Math.round(s0[1][1] + u * (s1[1][1] - s0[1][1]));
    lut[i * 3 + 2] = Math.round(s0[1][2] + u * (s1[1][2] - s0[1][2]));
  }
  return lut;
})();

export class SignalScope {
  constructor(waveCanvas, specCanvas) {
    this.waveCanvas = waveCanvas;
    this.specCanvas = specCanvas;
    this.waveCtx = waveCanvas.getContext('2d');
    this.specCtx = specCanvas.getContext('2d');

    // Rolling waveform peak envelopes (min, max) per pixel column
    this.maxCols = 640;
    this.waveMin = new Float32Array(this.maxCols);
    this.waveMax = new Float32Array(this.maxCols);
    this.markers = []; // { colOffsetFromRight: number, label: string, color: string }

    // Offscreen spectrogram canvas scrolled 2px per animation frame
    this.specBuf = document.createElement('canvas');
    this.specBuf.width = 512;
    this.specBuf.height = 96;
    this.specBufCtx = this.specBuf.getContext('2d', { willReadFrequently: true });
    this.specBufCtx.fillStyle = '#090d14';
    this.specBufCtx.fillRect(0, 0, this.specBuf.width, this.specBuf.height);

    this.analyser = null;
    this.sampleRate = 48000;
    this.timeData = null;
    this.freqData = null;
    this.rafId = 0;
    this.lastRmsDb = -90;
    this.onLevel = null;

    // Static real-audio Replay visualization state (waveform + real 0..22 kHz FFT spectrogram)
    this.staticView = null;

    // Live onset gate meter overlay (threshold_rms, floor_rms, armed)
    this.meter = { levelRms: 0, floorRms: 0, thresholdRms: 0, armed: false };
  }

  setMeter(m) {
    if (!m) return;
    this.meter.levelRms = m.level_rms ?? m.levelRms ?? 0;
    this.meter.floorRms = m.floor_rms ?? m.floorRms ?? 0;
    this.meter.thresholdRms = m.threshold_rms ?? m.thresholdRms ?? 0;
    this.meter.armed = Boolean(m.armed);
  }

  setStaticReplayBuffer(pcm, sampleRate, markers = [], currentTimeSec = 0) {
    if (!pcm || !pcm.length) {
      this.staticView = null;
      return;
    }
    const cols = 420;
    const wMin = new Float32Array(cols);
    const wMax = new Float32Array(cols);
    const step = pcm.length / cols;
    for (let c = 0; c < cols; c++) {
      const i0 = Math.floor(c * step);
      const i1 = Math.min(pcm.length, Math.max(i0 + 1, Math.floor((c + 1) * step)));
      let mn = 0;
      let mx = 0;
      for (let i = i0; i < i1; i++) {
        const v = pcm[i];
        if (v < mn) mn = v;
        if (v > mx) mx = v;
      }
      wMin[c] = mn;
      wMax[c] = mx;
    }

    // Compute real 256-point Hann-windowed magnitude spectrogram (0..22 kHz) into offscreen canvas
    const fftN = 256;
    const bins = fftN / 2;
    const specCanvas = document.createElement('canvas');
    specCanvas.width = cols;
    specCanvas.height = 64;
    const sctx = specCanvas.getContext('2d');
    const img = sctx.createImageData(cols, 64);

    // Precompute Hann window & cosine/sine tables (128x256 is tiny & takes <6 ms once per prompt!)
    const hann = new Float32Array(fftN);
    for (let n = 0; n < fftN; n++) hann[n] = 0.5 * (1 - Math.cos((2 * Math.PI * n) / (fftN - 1)));
    const re = new Float32Array(fftN);
    const im = new Float32Array(fftN);

    const bitRev = new Uint16Array(fftN);
    for (let i = 0; i < fftN; i++) {
      let x = i;
      let r = 0;
      for (let b = 0; b < 8; b++) {
        r = (r << 1) | (x & 1);
        x >>= 1;
      }
      bitRev[i] = r;
    }

    const fftInPlace = (aRe, aIm) => {
      for (let i = 0; i < fftN; i++) {
        const j = bitRev[i];
        if (j > i) {
          let t = aRe[i]; aRe[i] = aRe[j]; aRe[j] = t;
          t = aIm[i]; aIm[i] = aIm[j]; aIm[j] = t;
        }
      }
      for (let len = 2; len <= fftN; len <<= 1) {
        const ang = (-2 * Math.PI) / len;
        const wRe = Math.cos(ang);
        const wIm = Math.sin(ang);
        for (let i = 0; i < fftN; i += len) {
          let curRe = 1;
          let curIm = 0;
          const half = len >> 1;
          for (let j = 0; j < half; j++) {
            const uRe = aRe[i + j];
            const uIm = aIm[i + j];
            const vRe = aRe[i + j + half] * curRe - aIm[i + j + half] * curIm;
            const vIm = aRe[i + j + half] * curIm + aIm[i + j + half] * curRe;
            aRe[i + j] = uRe + vRe;
            aIm[i + j] = uIm + vIm;
            aRe[i + j + half] = uRe - vRe;
            aIm[i + j + half] = uIm - vIm;
            const nRe = curRe * wRe - curIm * wIm;
            curIm = curRe * wIm + curIm * wRe;
            curRe = nRe;
          }
        }
      }
    };

    for (let c = 0; c < cols; c++) {
      const center = Math.floor((c + 0.5) * step);
      const start = Math.max(0, Math.min(pcm.length - fftN, center - (fftN >> 1)));
      for (let n = 0; n < fftN; n++) {
        re[n] = (pcm[start + n] || 0) * hann[n];
        im[n] = 0;
      }
      fftInPlace(re, im);
      for (let y = 0; y < 64; y++) {
        const bin = Math.min(bins - 1, Math.max(0, Math.round((1 - y / 63) * (bins - 1))));
        const mag = Math.hypot(re[bin], im[bin]) / (fftN * 0.25);
        const db = 20 * Math.log10(Math.max(mag, 1e-5));
        const norm = Math.max(0, Math.min(255, Math.round(((db + 74) / 68) * 255)));
        const idx = (y * cols + c) * 4;
        img.data[idx] = SPEC_LUT[norm * 3];
        img.data[idx + 1] = SPEC_LUT[norm * 3 + 1];
        img.data[idx + 2] = SPEC_LUT[norm * 3 + 2];
        img.data[idx + 3] = 255;
      }
    }
    sctx.putImageData(img, 0, 0);

    this.staticView = {
      durationSec: pcm.length / sampleRate,
      sampleRate,
      wMin,
      wMax,
      specCanvas,
      markers,
      currentTimeSec,
    };
    this._render();
  }

  updateStaticPlayhead(currentTimeSec, activeStepIdx = -1) {
    if (!this.staticView) return;
    this.staticView.currentTimeSec = currentTimeSec;
    this.staticView.activeStepIdx = activeStepIdx;
    this._render();
  }

  clearStaticReplay() {
    this.staticView = null;
    this._render();
  }

  attachAnalyser(analyser, sampleRate = 48000) {
    this.analyser = analyser;
    this.sampleRate = sampleRate;
    if (analyser) {
      analyser.fftSize = 1024;
      analyser.smoothingTimeConstant = 0.15;
      analyser.minDecibels = -92;
      analyser.maxDecibels = -12;
      this.timeData = new Float32Array(analyser.fftSize);
      this.freqData = new Uint8Array(analyser.frequencyBinCount);
    }
    this.startLoop();
  }

  detachAnalyser() {
    this.analyser = null;
  }

  addClickMarker(label = '', color = '#34d399') {
    this.markers.push({ ageCols: 0, label, color });
    if (this.markers.length > 48) this.markers.shift();
  }

  clear() {
    this.waveMin.fill(0);
    this.waveMax.fill(0);
    this.markers = [];
    this.specBufCtx.fillStyle = '#090d14';
    this.specBufCtx.fillRect(0, 0, this.specBuf.width, this.specBuf.height);
    this._render();
  }

  startLoop() {
    if (this.rafId) return;
    const tick = () => {
      this._step();
      this._render();
      this.rafId = requestAnimationFrame(tick);
    };
    this.rafId = requestAnimationFrame(tick);
  }

  stopLoop() {
    if (this.rafId) {
      cancelAnimationFrame(this.rafId);
      this.rafId = 0;
    }
  }

  _step() {
    let mn = 0;
    let mx = 0;
    let rms = 0;

    if (this.analyser && this.timeData && this.freqData) {
      this.analyser.getFloatTimeDomainData(this.timeData);
      this.analyser.getByteFrequencyData(this.freqData);

      let sumSq = 0;
      for (let i = 0; i < this.timeData.length; i++) {
        const v = this.timeData[i];
        if (v < mn) mn = v;
        if (v > mx) mx = v;
        sumSq += v * v;
      }
      rms = Math.sqrt(sumSq / this.timeData.length);
      this.lastRmsDb = rms > 1e-6 ? 20 * Math.log10(rms) : -96;
      if (this.onLevel) this.onLevel(this.lastRmsDb, rms);

      // Scroll spectrogram left by 2 px and paint newest 0..22 kHz column
      const sw = this.specBuf.width;
      const sh = this.specBuf.height;
      const stepPx = 2;
      this.specBufCtx.drawImage(this.specBuf, stepPx, 0, sw - stepPx, sh, 0, 0, sw - stepPx, sh);

      const img = this.specBufCtx.createImageData(stepPx, sh);
      const nyquist = this.sampleRate / 2;
      const maxHz = Math.min(22050, nyquist);
      const bins = this.freqData.length;

      for (let y = 0; y < sh; y++) {
        const freqFrac = 1 - y / (sh - 1);
        const hz = freqFrac * maxHz;
        const bin = Math.min(bins - 1, Math.max(0, Math.round((hz / nyquist) * (bins - 1))));
        const val = this.freqData[bin];
        const r = SPEC_LUT[val * 3];
        const g = SPEC_LUT[val * 3 + 1];
        const b = SPEC_LUT[val * 3 + 2];
        for (let dx = 0; dx < stepPx; dx++) {
          const idx = (y * stepPx + dx) * 4;
          img.data[idx] = r;
          img.data[idx + 1] = g;
          img.data[idx + 2] = b;
          img.data[idx + 3] = 255;
        }
      }
      this.specBufCtx.putImageData(img, sw - stepPx, 0);
    }

    // Shift rolling waveform arrays left by 1
    this.waveMin.copyWithin(0, 1);
    this.waveMax.copyWithin(0, 1);
    this.waveMin[this.maxCols - 1] = mn;
    this.waveMax[this.maxCols - 1] = mx;

    for (const m of this.markers) m.ageCols += 1;
    while (this.markers.length && this.markers[0].ageCols > this.maxCols) {
      this.markers.shift();
    }
  }

  _resizeCanvas(canvas) {
    const rect = canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(1, Math.round(rect.width * dpr));
    const h = Math.max(1, Math.round(rect.height * dpr));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    return { w, h, dpr };
  }

  _render() {
    if (this.staticView) {
      this._renderStatic();
      return;
    }

    // 1. Waveform strip
    const { w: ww, h: wh, dpr } = this._resizeCanvas(this.waveCanvas);
    const wc = this.waveCtx;
    wc.fillStyle = '#090d14';
    wc.fillRect(0, 0, ww, wh);

    // Centerline
    wc.strokeStyle = 'rgba(148,163,184,0.16)';
    wc.lineWidth = dpr;
    wc.beginPath();
    wc.moveTo(0, wh / 2);
    wc.lineTo(ww, wh / 2);
    wc.stroke();

    // Waveform envelope (amplified cleanly for laptop mic keystrokes)
    const gain = 2.4;
    const mid = wh / 2;

    // Draw live trigger threshold & room floor overlay when armed/calibrated
    if (this.meter.thresholdRms > 0) {
      const threshAmp = Math.min(0.95, this.meter.thresholdRms * gain * 2.2);
      const yTopT = mid - threshAmp * (wh * 0.46);
      const yBotT = mid + threshAmp * (wh * 0.46);
      wc.save();
      wc.strokeStyle = this.meter.armed ? 'rgba(251, 191, 36, 0.55)' : 'rgba(148, 163, 184, 0.35)';
      wc.setLineDash([4 * dpr, 4 * dpr]);
      wc.lineWidth = dpr;
      wc.beginPath();
      wc.moveTo(0, yTopT);
      wc.lineTo(ww, yTopT);
      wc.moveTo(0, yBotT);
      wc.lineTo(ww, yBotT);
      wc.stroke();
      wc.restore();
    }

    wc.strokeStyle = '#34d399';
    wc.lineWidth = Math.max(1, dpr);
    wc.beginPath();
    for (let i = 0; i < this.maxCols; i++) {
      const x = (i / (this.maxCols - 1)) * ww;
      const yTop = mid - Math.min(1, Math.abs(this.waveMax[i]) * gain) * (wh * 0.46);
      const yBot = mid + Math.min(1, Math.abs(this.waveMin[i]) * gain) * (wh * 0.46);
      wc.moveTo(x, yTop);
      wc.lineTo(x, Math.max(yTop + dpr, yBot));
    }
    wc.stroke();

    // Click markers on waveform
    for (const m of this.markers) {
      const x = ((this.maxCols - 1 - m.ageCols) / (this.maxCols - 1)) * ww;
      wc.strokeStyle = m.color;
      wc.lineWidth = 1.25 * dpr;
      wc.beginPath();
      wc.moveTo(x, 0);
      wc.lineTo(x, wh);
      wc.stroke();
      if (m.label) {
        wc.fillStyle = m.color;
        wc.font = `700 ${Math.round(9 * dpr)}px ui-monospace, SFMono-Regular, Menlo, monospace`;
        wc.fillText(m.label === ' ' ? '␣' : m.label.toUpperCase(), x + 3 * dpr, 10 * dpr);
      }
    }

    // 2. Spectrogram strip (0..22 kHz)
    const { w: sw, h: sh } = this._resizeCanvas(this.specCanvas);
    const sc = this.specCtx;
    sc.drawImage(this.specBuf, 0, 0, sw, sh);

    // 8 kHz SSL Nyquist cutoff reference line (key AIE 3005 insight!)
    const nyq = Math.min(22050, this.sampleRate / 2);
    const y8k = (1 - 8000 / Math.max(nyq, 8001)) * sh;
    sc.save();
    sc.strokeStyle = 'rgba(248, 250, 252, 0.28)';
    sc.setLineDash([4 * dpr, 4 * dpr]);
    sc.lineWidth = dpr;
    sc.beginPath();
    sc.moveTo(0, y8k);
    sc.lineTo(sw, y8k);
    sc.stroke();
    sc.restore();

    // Click markers on spectrogram
    const specCols = this.specBuf.width / 2;
    for (const m of this.markers) {
      const frac = 1 - m.ageCols / specCols;
      if (frac < 0) continue;
      const x = frac * sw;
      sc.strokeStyle = 'rgba(52, 211, 153, 0.75)';
      sc.lineWidth = dpr;
      sc.beginPath();
      sc.moveTo(x, 0);
      sc.lineTo(x, sh);
      sc.stroke();
    }

    // Frequency scale labels
    sc.fillStyle = 'rgba(226, 232, 240, 0.72)';
    sc.font = `600 ${Math.round(8.5 * dpr)}px ui-monospace, SFMono-Regular, Menlo, monospace`;
    sc.fillText('22k', 4 * dpr, 9 * dpr);
    sc.fillText('8k', 4 * dpr, Math.max(18 * dpr, y8k - 2 * dpr));
    sc.fillText('0Hz', 4 * dpr, sh - 3 * dpr);
  }

  _renderStatic() {
    const sv = this.staticView;
    const { w: ww, h: wh, dpr } = this._resizeCanvas(this.waveCanvas);
    const wc = this.waveCtx;
    wc.fillStyle = '#090d14';
    wc.fillRect(0, 0, ww, wh);

    wc.strokeStyle = 'rgba(148,163,184,0.16)';
    wc.lineWidth = dpr;
    wc.beginPath();
    wc.moveTo(0, wh / 2);
    wc.lineTo(ww, wh / 2);
    wc.stroke();

    const cols = sv.wMin.length;
    const mid = wh / 2;
    const playFrac = Math.max(0, Math.min(1, sv.currentTimeSec / Math.max(0.01, sv.durationSec)));
    const playCol = Math.floor(playFrac * cols);

    for (let i = 0; i < cols; i++) {
      const x = (i / (cols - 1)) * ww;
      const yTop = mid - Math.min(1, Math.abs(sv.wMax[i]) * 1.15) * (wh * 0.46);
      const yBot = mid + Math.min(1, Math.abs(sv.wMin[i]) * 1.15) * (wh * 0.46);
      wc.strokeStyle = i <= playCol ? '#34d399' : 'rgba(100, 116, 139, 0.48)';
      wc.lineWidth = Math.max(1, dpr);
      wc.beginPath();
      wc.moveTo(x, yTop);
      wc.lineTo(x, Math.max(yTop + dpr, yBot));
      wc.stroke();
    }

    // Spectrogram strip (0..22 kHz)
    const { w: sw, h: sh } = this._resizeCanvas(this.specCanvas);
    const sc = this.specCtx;
    sc.drawImage(sv.specCanvas, 0, 0, sw, sh);

    // Dim future region beyond playhead slightly
    const px = playFrac * sw;
    if (px < sw) {
      sc.fillStyle = 'rgba(8, 12, 19, 0.42)';
      sc.fillRect(px, 0, sw - px, sh);
    }

    // 8 kHz cutoff line
    const nyq = Math.min(22050, sv.sampleRate / 2);
    const y8k = (1 - 8000 / Math.max(nyq, 8001)) * sh;
    sc.save();
    sc.strokeStyle = 'rgba(248, 250, 252, 0.30)';
    sc.setLineDash([4 * dpr, 4 * dpr]);
    sc.lineWidth = dpr;
    sc.beginPath();
    sc.moveTo(0, y8k);
    sc.lineTo(sw, y8k);
    sc.stroke();
    sc.restore();

    // Real click markers up to active step
    const activeIdx = sv.activeStepIdx ?? -1;
    sv.markers.forEach((m, idx) => {
      if (idx > activeIdx) return;
      const mx = (m.time_s / Math.max(0.01, sv.durationSec)) * ww;
      const col = m.ok ? 'rgba(52, 211, 153, 0.72)' : 'rgba(248, 113, 113, 0.85)';
      wc.strokeStyle = col;
      wc.lineWidth = dpr;
      wc.beginPath();
      wc.moveTo(mx, 0);
      wc.lineTo(mx, wh);
      wc.stroke();

      sc.strokeStyle = col;
      sc.lineWidth = dpr;
      sc.beginPath();
      sc.moveTo(mx, 0);
      sc.lineTo(mx, sh);
      sc.stroke();
    });

    // Playhead cursor
    if (activeIdx >= 0) {
      wc.strokeStyle = '#ffffff';
      wc.lineWidth = 1.6 * dpr;
      wc.beginPath();
      wc.moveTo(playFrac * ww, 0);
      wc.lineTo(playFrac * ww, wh);
      wc.stroke();

      sc.strokeStyle = '#ffffff';
      sc.lineWidth = 1.6 * dpr;
      sc.beginPath();
      sc.moveTo(px, 0);
      sc.lineTo(px, sh);
      sc.stroke();
    }

    sc.fillStyle = 'rgba(226, 232, 240, 0.80)';
    sc.font = `600 ${Math.round(8.5 * dpr)}px ui-monospace, SFMono-Regular, Menlo, monospace`;
    sc.fillText('22k', 4 * dpr, 9 * dpr);
    sc.fillText('8k', 4 * dpr, Math.max(18 * dpr, y8k - 2 * dpr));
    sc.fillText('0Hz', 4 * dpr, sh - 3 * dpr);
  }
}

export class MicCapture {
  constructor() {
    this.stream = null;
    this.context = null;
    this.source = null;
    this.analyser = null;
    this.node = null;
    this.track = null;
    this.sampleRate = 48000;
    this.dspOff = false;
    this.active = false;
    this.anchors = [];
    this.totalSamples = 0;
    this.onBlock = null;
  }

  async enable() {
    if (this.active) return this.getInfo();
    const context = new AudioContext({ sampleRate: 48000 });
    const resumed = context.resume().catch(() => {});
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        sampleRate: { ideal: 48000 },
        echoCancellation: false,
        noiseSuppression: false,
        autoGainControl: false,
      },
    });
    await resumed;
    await context.audioWorklet.addModule('/static/capture-worklet.js');

    const track = stream.getAudioTracks()[0];
    const source = context.createMediaStreamSource(stream);
    const analyser = context.createAnalyser();
    const node = new AudioWorkletNode(context, 'cockpit-capture', {
      channelCount: 1,
      channelCountMode: 'explicit',
      outputChannelCount: [1],
    });

    // Silent gain sink so worklet runs reliably without speaker feedback
    const silent = context.createGain();
    silent.gain.value = 0.0;
    source.connect(analyser);
    source.connect(node).connect(silent).connect(context.destination);

    this.stream = stream;
    this.context = context;
    this.source = source;
    this.analyser = analyser;
    this.node = node;
    this.track = track;
    this.sampleRate = context.sampleRate;
    const settings = track.getSettings();
    this.dspOff =
      settings.echoCancellation !== true &&
      settings.noiseSuppression !== true &&
      settings.autoGainControl !== true;
    this.active = true;
    this.anchors = [];
    this.totalSamples = 0;

    node.port.onmessage = ({ data }) => {
      if (!data || typeof data !== 'object') return;
      if (data.type === 'started') {
        this.totalSamples = 0;
        this.anchors = [{ sample_index: 0, perf_ms: performance.now() }];
      } else if (data.type === 'block') {
        this.totalSamples = data.end_sample;
        this.anchors.push({ sample_index: data.end_sample, perf_ms: performance.now() });
        if (this.anchors.length > 240) this.anchors.shift();
        if (this.onBlock) this.onBlock(data.samples, data.end_sample);
      }
    };

    node.port.postMessage('start');
    return this.getInfo();
  }

  restartCounter() {
    if (!this.active || !this.node) return;
    this.anchors = [{ sample_index: 0, perf_ms: performance.now() }];
    this.totalSamples = 0;
    this.node.port.postMessage('start');
  }

  estimateSampleIndex(perfMs) {
    if (!this.anchors.length) return this.totalSamples;
    const last = this.anchors[this.anchors.length - 1];
    if (perfMs >= last.perf_ms) {
      return Math.max(0, Math.round(last.sample_index + ((perfMs - last.perf_ms) * this.sampleRate) / 1000));
    }
    const first = this.anchors[0];
    if (perfMs <= first.perf_ms) {
      return Math.max(0, Math.round(first.sample_index + ((perfMs - first.perf_ms) * this.sampleRate) / 1000));
    }
    let lo = 0;
    let hi = this.anchors.length - 1;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (this.anchors[mid].perf_ms <= perfMs) lo = mid;
      else hi = mid;
    }
    const a = this.anchors[lo];
    const b = this.anchors[hi];
    const dt = b.perf_ms - a.perf_ms;
    const ratio = dt > 0 ? (perfMs - a.perf_ms) / dt : 0;
    return Math.max(0, Math.round(a.sample_index + ratio * (b.sample_index - a.sample_index)));
  }

  getInfo() {
    const s = this.track?.getSettings?.() || {};
    return {
      active: this.active,
      sampleRate: this.sampleRate,
      dspOff: this.dspOff,
      label: this.track?.label || 'Built-in Microphone',
      echoCancellation: s.echoCancellation,
      noiseSuppression: s.noiseSuppression,
      autoGainControl: s.autoGainControl,
    };
  }

  disable() {
    if (!this.active) return;
    this.active = false;
    try {
      this.node?.port.postMessage('stop');
      this.node?.port.close();
      this.stream?.getTracks().forEach(t => t.stop());
      void this.context?.close().catch(() => {});
    } catch {
      // ignore
    }
    this.stream = null;
    this.context = null;
    this.source = null;
    this.analyser = null;
    this.node = null;
    this.track = null;
  }
}
