// Live dynamic 2D Embedding Space Clustering canvas (Fig 4a -> 4b viridis aesthetic).
// Animates real warm-started IncrementalTSNE coordinates smoothly as encoder weights update,
// distinguishes room calibration dots (white ring) from probe dots, and renders <1 ms live drops.

const QWERTY_X = {
  q: 0.5, w: 1.5, e: 2.5, r: 3.5, t: 4.5, y: 5.5, u: 6.5, i: 7.5, o: 8.5, p: 9.5,
  a: 0.75, s: 1.75, d: 2.75, f: 3.75, g: 4.75, h: 5.75, j: 6.75, k: 7.75, l: 8.75,
  z: 1.25, x: 2.25, c: 3.25, v: 4.25, b: 5.25, n: 6.25, m: 7.25,
  space: 4.9,
};

const VIRIDIS_STOPS = [
  [0.0, [68, 1, 84]],
  [0.14, [72, 40, 120]],
  [0.28, [62, 74, 137]],
  [0.42, [49, 104, 142]],
  [0.56, [38, 130, 142]],
  [0.70, [53, 183, 121]],
  [0.85, [144, 215, 67]],
  [1.0, [253, 231, 37]],
];

export function viridisForKey(key) {
  const x = QWERTY_X[key] ?? 4.9;
  const t = Math.max(0, Math.min(1, (x - 0.5) / 9.0));
  let s0 = VIRIDIS_STOPS[0];
  let s1 = VIRIDIS_STOPS[VIRIDIS_STOPS.length - 1];
  for (let i = 0; i < VIRIDIS_STOPS.length - 1; i++) {
    if (t >= VIRIDIS_STOPS[i][0] && t <= VIRIDIS_STOPS[i + 1][0]) {
      s0 = VIRIDIS_STOPS[i];
      s1 = VIRIDIS_STOPS[i + 1];
      break;
    }
  }
  const u = s1[0] === s0[0] ? 0 : (t - s0[0]) / (s1[0] - s0[0]);
  const r = Math.round(s0[1][0] + u * (s1[1][0] - s0[1][0]));
  const g = Math.round(s0[1][1] + u * (s1[1][1] - s0[1][1]));
  const b = Math.round(s0[1][2] + u * (s1[1][2] - s0[1][2]));
  return `rgb(${r},${g},${b})`;
}

export class EmbeddingViz {
  constructor(canvas, onStateChange) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.onStateChange = onStateChange;

    // Live animated cloud state
    this.labels = [];
    this.colors = [];
    this.isRoom = [];
    this.curX = [];
    this.curY = [];
    this.startX = [];
    this.startY = [];
    this.targetX = [];
    this.targetY = [];
    this.curCentroids = {};
    this.startCentroids = {};
    this.targetCentroids = {};
    this.newArrivalIdx = -1;
    this.newArrivalUntil = 0;

    this.animatingSpring = false;
    this.springStart = 0;
    this.springDuration = 420;

    // Real multi-epoch full-overfit trajectory (optional playback)
    this.trajectory = [];
    this.trajPos = 0;
    this.animatingTraj = false;
    this.trajStart = 0;
    this.trajDuration = 3500;

    this.bounds = { minX: -2.2, maxX: 2.2, minY: -2.2, maxY: 2.2 };
    this.liveTrail = [];
    this.rafId = 0;

    new ResizeObserver(() => this.render()).observe(this.canvas);
    this._startLoop();
  }

  setPayload(payload) {
    this.trajectory = Array.isArray(payload.trajectory) ? payload.trajectory : [];
    const frame = payload.frame || (this.trajectory.length ? this.trajectory[this.trajectory.length - 1] : null);
    this.animatingTraj = false;
    this.trajPos = Math.max(0, this.trajectory.length - 1);
    this.liveTrail = [];
    if (frame) {
      this._snapToFrame(frame);
    }
    this.render();
  }

  _snapToFrame(frame) {
    this.labels = frame.labels || [];
    this.colors = this.labels.map(k => viridisForKey(k));
    this.isRoom = frame.is_room || new Array(this.labels.length).fill(false);
    this.curX = [...(frame.x || [])];
    this.curY = [...(frame.y || [])];
    this.startX = [...this.curX];
    this.startY = [...this.curY];
    this.targetX = [...this.curX];
    this.targetY = [...this.curY];
    this.curCentroids = { ...(frame.centroids || {}) };
    this.startCentroids = { ...this.curCentroids };
    this.targetCentroids = { ...this.curCentroids };
    this.animatingSpring = false;
    this.newArrivalIdx = -1;
    this._recomputeBounds([this.curX], [this.curY]);
    if (this.onStateChange) {
      this.onStateChange({
        mode: 'snap',
        epoch: frame.epoch,
        step: frame.step,
        nPoints: this.labels.length,
        nRoom: frame.n_room_points ?? this.isRoom.filter(Boolean).length,
        clusterSep: frame.cluster_sep,
        valTop1: frame.val_top1,
        roomValTop1: frame.room_val_top1,
        roomValN: frame.room_val_n,
        trajMax: Math.max(0, this.trajectory.length - 1),
        trajPos: this.trajPos,
      });
    }
  }

  applyLiveUpdate(frame, { appendTraj = false } = {}) {
    if (!frame || !Array.isArray(frame.x)) return;
    this.animatingTraj = false;
    const oldLen = this.curX.length;
    const newLen = frame.x.length;

    if (oldLen === 0) {
      this._snapToFrame(frame);
      if (appendTraj) {
        this.trajectory = [frame];
        this.trajPos = 0;
      }
      this.render();
      return;
    }

    // Freeze current interpolated positions as spring start
    this.startX = new Array(newLen);
    this.startY = new Array(newLen);
    for (let i = 0; i < newLen; i++) {
      if (i < oldLen) {
        this.startX[i] = this.curX[i];
        this.startY[i] = this.curY[i];
      } else {
        this.startX[i] = frame.x[i];
        this.startY[i] = frame.y[i];
      }
    }
    this.targetX = [...frame.x];
    this.targetY = [...frame.y];
    this.labels = frame.labels || this.labels;
    this.colors = this.labels.map(k => viridisForKey(k));
    this.isRoom = frame.is_room || new Array(newLen).fill(false);

    this.startCentroids = { ...this.curCentroids };
    this.targetCentroids = { ...(frame.centroids || {}) };

    if (newLen > oldLen) {
      this.newArrivalIdx = oldLen;
      this.newArrivalUntil = performance.now() + 1150;
    }

    this._recomputeBounds([this.startX, this.targetX], [this.startY, this.targetY]);
    this.springStart = performance.now();
    this.springDuration = 420;
    this.animatingSpring = true;

    if (appendTraj) {
      if (frame.epoch === 0) this.trajectory = [frame];
      else this.trajectory.push(frame);
      this.trajPos = Math.max(0, this.trajectory.length - 1);
    }

    if (this.onStateChange) {
      this.onStateChange({
        mode: 'live_update',
        epoch: frame.epoch,
        step: frame.step,
        nPoints: newLen,
        nRoom: frame.n_room_points ?? this.isRoom.filter(Boolean).length,
        clusterSep: frame.cluster_sep,
        valTop1: frame.val_top1,
        roomValTop1: frame.room_val_top1,
        roomValN: frame.room_val_n,
        updateMs: frame.update_ms,
        trajMax: Math.max(0, this.trajectory.length - 1),
        trajPos: this.trajPos,
      });
    }
  }

  playTrajectory(durationMs = 3500) {
    if (this.trajectory.length < 2) return;
    this.animatingSpring = false;
    this.animatingTraj = true;
    this.trajFrom = 0;
    this.trajTo = this.trajectory.length - 1;
    this.trajStart = performance.now();
    this.trajDuration = durationMs;
  }

  setTrajectoryPos(pos) {
    if (!this.trajectory.length) return;
    this.animatingTraj = false;
    this.animatingSpring = false;
    this.trajPos = Math.max(0, Math.min(this.trajectory.length - 1, pos));
    this._applyTrajInterpolation(this.trajPos);
    this.render();
  }

  _applyTrajInterpolation(pos) {
    if (!this.trajectory.length) return;
    const i0 = Math.floor(pos);
    const i1 = Math.min(this.trajectory.length - 1, i0 + 1);
    const alpha = pos - i0;
    const f0 = this.trajectory[i0];
    const f1 = this.trajectory[i1];
    const n = Math.min(f0.x.length, f1.x.length);

    this.labels = (f1.labels || f0.labels).slice(0, n);
    this.colors = this.labels.map(k => viridisForKey(k));
    this.isRoom = (f1.is_room || new Array(n).fill(false)).slice(0, n);
    this.curX = new Array(n);
    this.curY = new Array(n);
    for (let i = 0; i < n; i++) {
      this.curX[i] = f0.x[i] + (f1.x[i] - f0.x[i]) * alpha;
      this.curY[i] = f0.y[i] + (f1.y[i] - f0.y[i]) * alpha;
    }

    const c0 = f0.centroids || {};
    const c1 = f1.centroids || {};
    const cOut = {};
    for (const k of Object.keys(c1)) {
      const p0 = c0[k] || c1[k];
      const p1 = c1[k];
      cOut[k] = [p0[0] + (p1[0] - p0[0]) * alpha, p0[1] + (p1[1] - p0[1]) * alpha];
    }
    this.curCentroids = cOut;
    this._recomputeBounds([this.curX], [this.curY]);

    const ref = alpha >= 0.5 ? f1 : f0;
    if (this.onStateChange) {
      this.onStateChange({
        mode: 'traj',
        epoch: ref.epoch,
        nPoints: n,
        nRoom: ref.n_room_points ?? this.isRoom.filter(Boolean).length,
        clusterSep: ref.cluster_sep,
        valTop1: ref.val_top1,
        roomValTop1: ref.room_val_top1,
        roomValN: ref.room_val_n,
        trajMax: Math.max(0, this.trajectory.length - 1),
        trajPos: pos,
      });
    }
  }

  _recomputeBounds(xLists, yLists) {
    let minX = Infinity;
    let maxX = -Infinity;
    let minY = Infinity;
    let maxY = -Infinity;
    for (const xs of xLists) {
      for (const v of xs) {
        if (v < minX) minX = v;
        if (v > maxX) maxX = v;
      }
    }
    for (const ys of yLists) {
      for (const v of ys) {
        if (v < minY) minY = v;
        if (v > maxY) maxY = v;
      }
    }
    if (!Number.isFinite(minX)) {
      this.bounds = { minX: -2.0, maxX: 2.0, minY: -2.0, maxY: 2.0 };
      return;
    }
    const padX = Math.max(0.25, (maxX - minX) * 0.11);
    const padY = Math.max(0.25, (maxY - minY) * 0.11);
    this.bounds = { minX: minX - padX, maxX: maxX + padX, minY: minY - padY, maxY: maxY + padY };
  }

  pushLivePoint(emb2d, topLabel, nearestCentroids = []) {
    if (!Array.isArray(emb2d) || emb2d.length < 2) return;
    if (this.animatingTraj && this.trajectory.length > 0) {
      this.setTrajectoryPos(this.trajectory.length - 1);
    }
    this.liveTrail.push({
      x: emb2d[0],
      y: emb2d[1],
      ts: performance.now(),
      label: topLabel || '',
      nearest: nearestCentroids || [],
    });
    if (this.liveTrail.length > 8) this.liveTrail.shift();
    this.render();
  }

  clearLiveTrail() {
    this.liveTrail = [];
    this.render();
  }

  _startLoop() {
    const tick = now => {
      let needDraw = false;
      if (this.animatingSpring) {
        const t = Math.min(1, (now - this.springStart) / Math.max(1, this.springDuration));
        const ease = 1 - Math.pow(1 - t, 3);
        const n = this.targetX.length;
        this.curX.length = n;
        this.curY.length = n;
        for (let i = 0; i < n; i++) {
          this.curX[i] = this.startX[i] + (this.targetX[i] - this.startX[i]) * ease;
          this.curY[i] = this.startY[i] + (this.targetY[i] - this.startY[i]) * ease;
        }
        const cNext = {};
        for (const k of Object.keys(this.targetCentroids)) {
          const p0 = this.startCentroids[k] || this.targetCentroids[k];
          const p1 = this.targetCentroids[k];
          cNext[k] = [p0[0] + (p1[0] - p0[0]) * ease, p0[1] + (p1[1] - p0[1]) * ease];
        }
        this.curCentroids = cNext;
        needDraw = true;
        if (t >= 1) this.animatingSpring = false;
      } else if (this.animatingTraj) {
        const t = Math.min(1, (now - this.trajStart) / Math.max(1, this.trajDuration));
        const ease = t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
        this.trajPos = this.trajFrom + (this.trajTo - this.trajFrom) * ease;
        this._applyTrajInterpolation(this.trajPos);
        needDraw = true;
        if (t >= 1) {
          this.animatingTraj = false;
          this.trajPos = this.trajTo;
          this._applyTrajInterpolation(this.trajPos);
        }
      }

      if (this.newArrivalIdx >= 0 && now < this.newArrivalUntil) needDraw = true;
      else if (this.newArrivalIdx >= 0) this.newArrivalIdx = -1;

      if (this.liveTrail.length) {
        const newest = this.liveTrail[this.liveTrail.length - 1];
        if (now - newest.ts < 1800) needDraw = true;
      }

      if (needDraw) this.render();
      this.rafId = requestAnimationFrame(tick);
    };
    this.rafId = requestAnimationFrame(tick);
  }

  _toCanvas(x, y, W, H, pad) {
    const { minX, maxX, minY, maxY } = this.bounds;
    const nx = (x - minX) / Math.max(1e-6, maxX - minX);
    const ny = (y - minY) / Math.max(1e-6, maxY - minY);
    return [pad + nx * (W - pad * 2), H - pad - ny * (H - pad * 2)];
  }

  render() {
    const rect = this.canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const W = Math.max(10, Math.round(rect.width * dpr));
    const H = Math.max(10, Math.round(rect.height * dpr));
    if (this.canvas.width !== W || this.canvas.height !== H) {
      this.canvas.width = W;
      this.canvas.height = H;
    }

    const ctx = this.ctx;
    ctx.fillStyle = '#090d14';
    ctx.fillRect(0, 0, W, H);

    const pad = 16 * dpr;
    ctx.strokeStyle = 'rgba(148,163,184,0.08)';
    ctx.lineWidth = dpr;
    for (let i = 1; i <= 3; i++) {
      const gx = pad + ((W - pad * 2) * i) / 4;
      const gy = pad + ((H - pad * 2) * i) / 4;
      ctx.beginPath();
      ctx.moveTo(gx, pad);
      ctx.lineTo(gx, H - pad);
      ctx.moveTo(pad, gy);
      ctx.lineTo(W - pad, gy);
      ctx.stroke();
    }

    const n = Math.min(this.curX.length, this.curY.length, this.colors.length);
    if (n === 0) return;

    const now = performance.now();
    const rProbe = Math.max(2.0, 2.35 * dpr);
    const rRoom = Math.max(2.6, 2.9 * dpr);

    // 1. Background / probe dots
    ctx.globalAlpha = 0.78;
    for (let i = 0; i < n; i++) {
      if (this.isRoom[i]) continue;
      const [px, py] = this._toCanvas(this.curX[i], this.curY[i], W, H, pad);
      ctx.fillStyle = this.colors[i];
      ctx.beginPath();
      ctx.arc(px, py, rProbe, 0, Math.PI * 2);
      ctx.fill();
    }

    // 2. Live room calibration dots with crisp white ring (+ arrival halo when new batch lands)
    ctx.globalAlpha = 0.94;
    for (let i = 0; i < n; i++) {
      if (!this.isRoom[i]) continue;
      const [px, py] = this._toCanvas(this.curX[i], this.curY[i], W, H, pad);
      ctx.fillStyle = this.colors[i];
      ctx.beginPath();
      ctx.arc(px, py, rRoom, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.65)';
      ctx.lineWidth = 0.9 * dpr;
      ctx.stroke();

      if (this.newArrivalIdx >= 0 && i >= this.newArrivalIdx && now < this.newArrivalUntil) {
        const age = (now - (this.newArrivalUntil - 1150)) / 1150;
        ctx.strokeStyle = `rgba(52, 211, 153, ${(1 - age) * 0.85})`;
        ctx.lineWidth = 1.4 * dpr;
        ctx.beginPath();
        ctx.arc(px, py, rRoom + age * 8 * dpr, 0, Math.PI * 2);
        ctx.stroke();
      }
    }
    ctx.globalAlpha = 1.0;

    // 3. Centroid labels
    const latest = this.liveTrail.length ? this.liveTrail[this.liveTrail.length - 1] : null;
    const topSet = new Map();
    if (latest && !this.animatingTraj) {
      latest.nearest.forEach((nc, idx) => topSet.set(nc.key, idx));
    }

    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    for (const k of Object.keys(this.curCentroids)) {
      const pt = this.curCentroids[k];
      if (!pt) continue;
      const [px, py] = this._toCanvas(pt[0], pt[1], W, H, pad);
      const rank = topSet.has(k) ? topSet.get(k) : -1;
      const lbl = k === 'space' ? '␣' : k.toUpperCase();

      ctx.font = rank === 0
        ? `800 ${Math.round(12 * dpr)}px ui-monospace, SFMono-Regular, Menlo, monospace`
        : rank > 0
          ? `700 ${Math.round(10.5 * dpr)}px ui-monospace, SFMono-Regular, Menlo, monospace`
          : `700 ${Math.round(9.5 * dpr)}px ui-monospace, SFMono-Regular, Menlo, monospace`;

      ctx.lineWidth = 3.2 * dpr;
      ctx.strokeStyle = 'rgba(9, 13, 20, 0.92)';
      ctx.strokeText(lbl, px, py);
      ctx.fillStyle = rank === 0 ? '#34d399' : rank === 1 ? '#38bdf8' : rank === 2 ? '#c084fc' : '#e2e8f0';
      ctx.fillText(lbl, px, py);
    }

    // 4. Live keystroke breadcrumb + vectors to Top-3 nearest centroids
    if (latest && !this.animatingTraj) {
      for (let i = 0; i < this.liveTrail.length - 1; i++) {
        const pt = this.liveTrail[i];
        const [tx, ty] = this._toCanvas(pt.x, pt.y, W, H, pad);
        const fade = (i + 1) / this.liveTrail.length;
        ctx.fillStyle = `rgba(52, 211, 153, ${0.18 + 0.35 * fade})`;
        ctx.beginPath();
        ctx.arc(tx, ty, 3 * dpr, 0, Math.PI * 2);
        ctx.fill();
      }

      const [lx, ly] = this._toCanvas(latest.x, latest.y, W, H, pad);
      const vecColors = ['rgba(52, 211, 153, 0.85)', 'rgba(56, 189, 248, 0.65)', 'rgba(192, 132, 252, 0.50)'];
      latest.nearest.slice(0, 3).forEach((nc, idx) => {
        const liveCent = this.curCentroids[nc.key];
        const cx0 = liveCent ? liveCent[0] : nc.cx;
        const cy0 = liveCent ? liveCent[1] : nc.cy;
        const [cx, cy] = this._toCanvas(cx0, cy0, W, H, pad);
        ctx.save();
        ctx.strokeStyle = vecColors[idx];
        ctx.lineWidth = (idx === 0 ? 1.8 : 1.15) * dpr;
        ctx.setLineDash(idx === 0 ? [] : [4 * dpr, 3 * dpr]);
        ctx.beginPath();
        ctx.moveTo(lx, ly);
        ctx.lineTo(cx, cy);
        ctx.stroke();
        ctx.restore();
      });

      const age = Math.min(1, (now - latest.ts) / 900);
      if (age < 1) {
        ctx.strokeStyle = `rgba(52, 211, 153, ${(1 - age) * 0.85})`;
        ctx.lineWidth = 2 * dpr;
        ctx.beginPath();
        ctx.arc(lx, ly, (6 + age * 22) * dpr, 0, Math.PI * 2);
        ctx.stroke();
      }

      ctx.fillStyle = '#34d399';
      ctx.beginPath();
      ctx.arc(lx, ly, 5.5 * dpr, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 2 * dpr;
      ctx.stroke();
    }
  }
}
