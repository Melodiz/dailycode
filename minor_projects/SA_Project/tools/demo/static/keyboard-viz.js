// Hero 27-Key QWERTY Probability Activation Map & Calibration Heatmap.
// Perceptual light -> deep dark shading: higher probability p(key | audio) = darker keycap.

const QWERTY_ROWS = [
  ['q', 'w', 'e', 'r', 't', 'y', 'u', 'i', 'o', 'p'],
  ['a', 's', 'd', 'f', 'g', 'h', 'j', 'k', 'l'],
  ['z', 'x', 'c', 'v', 'b', 'n', 'm'],
];

const ALL_27 = [...QWERTY_ROWS.flat(), 'space'];

function mixRgb(a, b, t) {
  const u = Math.max(0, Math.min(1, t));
  const r = Math.round(a[0] + (b[0] - a[0]) * u);
  const g = Math.round(a[1] + (b[1] - a[1]) * u);
  const bl = Math.round(a[2] + (b[2] - a[2]) * u);
  return `rgb(${r}, ${g}, ${bl})`;
}

// Smooth light-to-dark activation palette (darker = higher p):
// p=0%: cool pale slate (#dce5f2) -> mid cobalt-slate (#5c7ea8) -> p=100%: deep midnight navy (#091734)
function probFillColor(p) {
  const t = Math.pow(Math.max(0, Math.min(1, p)), 0.52);
  if (t <= 0.5) {
    return mixRgb([220, 229, 242], [79, 114, 162], t * 2.0);
  }
  return mixRgb([79, 114, 162], [9, 23, 52], (t - 0.5) * 2.0);
}

function probBorderColor(p, rank) {
  if (rank === 1) return '#34d399';
  if (rank === 2) return '#38bdf8';
  if (rank === 3) return '#a78bfa';
  const t = Math.pow(Math.max(0, Math.min(1, p)), 0.52);
  return mixRgb([178, 194, 216], [30, 58, 110], t);
}

function calFillColor(count) {
  const u = Math.min(1, Math.max(0, count / 18));
  if (count === 0) return 'rgb(218, 227, 240)';
  if (u < 0.45) return mixRgb([218, 227, 240], [116, 146, 186], u / 0.45);
  return mixRgb([116, 146, 186], [13, 38, 68], (u - 0.45) / 0.55);
}

export class KeyboardActivationViz {
  constructor(containerEl, historyEl, summaryEl, onSelectStep = null) {
    this.containerEl = containerEl;
    this.historyEl = historyEl;
    this.summaryEl = summaryEl;
    this.onSelectStep = onSelectStep;
    this.keyEls = new Map();
    this.steps = [];
    this.selectedIdx = -1;
    this._buildDom();
  }

  _buildDom() {
    const grid = document.createElement('div');
    grid.className = 'hero-qwerty-grid';
    grid.setAttribute('aria-label', '27-key acoustic probability activation map');

    QWERTY_ROWS.forEach((rowKeys, rIdx) => {
      const row = document.createElement('div');
      row.className = `hq-row r${rIdx}`;
      for (const k of rowKeys) {
        row.appendChild(this._makeCap(k, k.toUpperCase(), false));
      }
      grid.appendChild(row);
    });

    const spaceRow = document.createElement('div');
    spaceRow.className = 'hq-row r3';
    spaceRow.appendChild(this._makeCap('space', 'SPACE', true));
    grid.appendChild(spaceRow);

    this.containerEl.replaceChildren(grid);
  }

  _makeCap(key, labelText, isSpace) {
    const cap = document.createElement('div');
    cap.className = isSpace ? 'hkey space' : 'hkey';
    cap.dataset.key = key;

    const badge = document.createElement('span');
    badge.className = 'hk-rank';
    badge.hidden = true;

    const lbl = document.createElement('span');
    lbl.className = 'hk-lbl';
    lbl.textContent = labelText;

    const sub = document.createElement('span');
    sub.className = 'hk-sub';
    sub.textContent = '0%';

    const barTrack = document.createElement('div');
    barTrack.className = 'hk-bar-track';
    const barFill = document.createElement('div');
    barFill.className = 'hk-bar-fill';
    barTrack.appendChild(barFill);

    cap.append(badge, lbl, sub, barTrack);
    this.keyEls.set(key, { cap, badge, lbl, sub, barTrack, barFill });
    return cap;
  }

  clear() {
    for (const entry of this.keyEls.values()) {
      entry.cap.classList.remove('rank-1', 'rank-2', 'rank-3', 'dark-text', 'light-text', 'cal-ready', 'cal-flash');
      entry.cap.classList.add('dark-text');
      entry.cap.style.background = '#dce5f2';
      entry.cap.style.borderColor = '#b4c4da';
      entry.cap.style.boxShadow = '';
      entry.badge.hidden = true;
      entry.sub.textContent = '—';
      entry.barFill.style.width = '0%';
      entry.barFill.style.background = '#34d399';
    }
    if (this.summaryEl) this.summaryEl.textContent = 'Ready · Waiting for keystroke';
  }

  renderProbabilities(probs27 = null, top3 = [], meta = {}) {
    const pMap = { ...(probs27 || {}) };
    if ((!probs27 || !Object.keys(pMap).length) && Array.isArray(top3)) {
      for (const item of top3) {
        const k = item.label || item.key;
        if (k) pMap[k] = Number(item.prob || 0);
      }
    }

    const rankByKey = new Map();
    const sorted = Object.entries(pMap).sort((a, b) => b[1] - a[1]);
    if (sorted.length) {
      sorted.slice(0, 3).forEach(([k], idx) => rankByKey.set(k, idx + 1));
    } else if (Array.isArray(top3)) {
      top3.slice(0, 3).forEach((item, idx) => {
        const k = item.label || item.key;
        if (k) rankByKey.set(k, idx + 1);
      });
    }

    for (const k of ALL_27) {
      const entry = this.keyEls.get(k);
      if (!entry) continue;
      const p = Math.max(0, Math.min(1, Number(pMap[k] || 0)));
      const rank = rankByKey.get(k) || 0;
      const t = Math.pow(p, 0.52);

      entry.cap.classList.remove('rank-1', 'rank-2', 'rank-3', 'dark-text', 'light-text', 'cal-ready', 'cal-flash');
      if (rank >= 1 && rank <= 3) entry.cap.classList.add(`rank-${rank}`);
      entry.cap.classList.add(t >= 0.42 ? 'light-text' : 'dark-text');

      entry.cap.style.background = probFillColor(p);
      entry.cap.style.borderColor = probBorderColor(p, rank);
      entry.cap.style.boxShadow =
        rank === 1
          ? '0 0 18px rgba(52, 211, 153, 0.45), inset 0 0 0 1px rgba(52, 211, 153, 0.5)'
          : rank === 2
            ? '0 0 10px rgba(56, 189, 248, 0.30)'
            : '';

      if (rank >= 1 && rank <= 3) {
        entry.badge.hidden = false;
        entry.badge.textContent = `#${rank}`;
        entry.badge.className = `hk-rank r${rank}`;
      } else {
        entry.badge.hidden = true;
      }

      const pct = p * 100;
      entry.sub.textContent = pct >= 10 ? `${Math.round(pct)}%` : pct >= 1 ? `${pct.toFixed(1)}%` : pct >= 0.1 ? `${pct.toFixed(1)}%` : '0%';
      entry.barFill.style.width = `${Math.round(p * 100)}%`;
      entry.barFill.style.background =
        rank === 1 ? '#34d399' : rank === 2 ? '#38bdf8' : rank === 3 ? '#a78bfa' : 'rgba(56, 189, 248, 0.65)';
    }

    if (this.summaryEl) {
      const head = sorted.slice(0, 3).map(([k, p], idx) => {
        const name = k === 'space' ? 'SPC' : k.toUpperCase();
        return `#${idx + 1} ${name} ${Math.round(p * 100)}%`;
      });
      const noiseTxt = typeof meta.noiseProb === 'number' ? ` · Noise ${Math.round(meta.noiseProb * 100)}%` : '';
      this.summaryEl.textContent = head.length ? head.join(' · ') + noiseTxt : 'Ready';
    }
  }

  renderCalibrationHeatmap(counts = {}, perKeyAcc = {}, flashKey = null) {
    let total = 0;
    let readyKeys = 0;
    for (const k of ALL_27) {
      const c = Number(counts[k] || 0);
      total += c;
      if (c >= 15) readyKeys += 1;
      const entry = this.keyEls.get(k);
      if (!entry) continue;

      entry.cap.classList.remove('rank-1', 'rank-2', 'rank-3', 'dark-text', 'light-text', 'cal-ready', 'cal-flash');
      const isDark = c >= 7;
      entry.cap.classList.add(isDark ? 'light-text' : 'dark-text');
      entry.cap.style.background = calFillColor(c);
      if (c >= 15) {
        entry.cap.classList.add('cal-ready');
        entry.cap.style.borderColor = '#34d399';
        entry.cap.style.boxShadow = '0 0 10px rgba(52, 211, 153, 0.28)';
      } else {
        entry.cap.style.borderColor = c > 0 ? '#6482a8' : '#b4c4da';
        entry.cap.style.boxShadow = '';
      }
      entry.badge.hidden = true;
      const acc = perKeyAcc[k];
      const accStr = typeof acc === 'number' ? `${Math.round(acc * 100)}%` : '—';
      entry.sub.textContent = `${c} · ${accStr}`;
      entry.barFill.style.width = `${Math.min(100, Math.round((c / 15) * 100))}%`;
      entry.barFill.style.background = c >= 15 ? '#34d399' : '#38bdf8';

      if (flashKey && flashKey === k) {
        entry.cap.classList.add('cal-flash');
        setTimeout(() => entry.cap.classList.remove('cal-flash'), 260);
      }
    }
    if (this.summaryEl) {
      this.summaryEl.textContent = `${total} room samples · ${readyKeys}/27 keys ≥15`;
    }
  }

  resetHistory() {
    this.steps = [];
    this.selectedIdx = -1;
    this.clear();
    this._renderHistoryStrip();
  }

  pushStep(step) {
    this.steps.push(step);
    this.selectedIdx = this.steps.length - 1;
    this.renderProbabilities(step.probs_27, step.top3_acoustic, { noiseProb: step.noise_prob });
    this._renderHistoryStrip();
  }

  setSteps(steps, activeIdx = null) {
    this.steps = Array.isArray(steps) ? [...steps] : [];
    if (!this.steps.length) {
      this.selectedIdx = -1;
      this.clear();
      this._renderHistoryStrip();
      return;
    }
    const idx = activeIdx != null ? Math.max(0, Math.min(this.steps.length - 1, activeIdx)) : this.steps.length - 1;
    this.selectedIdx = idx;
    const st = this.steps[idx];
    this.renderProbabilities(st.probs_27, st.top3_acoustic, { noiseProb: st.noise_prob });
    this._renderHistoryStrip();
  }

  selectStep(idx) {
    if (idx < 0 || idx >= this.steps.length) return;
    this.selectedIdx = idx;
    const st = this.steps[idx];
    this.renderProbabilities(st.probs_27, st.top3_acoustic, { noiseProb: st.noise_prob });
    this._renderHistoryStrip();
    if (this.onSelectStep) this.onSelectStep(idx, st);
  }

  _renderHistoryStrip() {
    if (!this.historyEl) return;
    if (!this.steps.length) {
      this.historyEl.innerHTML = '<span class="hist-empty">Recent clicks appear here — click any pill to inspect its 27-key activation map</span>';
      return;
    }
    const maxShow = 16;
    const start = Math.max(0, this.steps.length - maxShow);
    const pills = [];
    for (let i = start; i < this.steps.length; i++) {
      const st = this.steps[i];
      const top = st.top3_acoustic?.[0];
      const ch = st.raw_char === ' ' ? '␣' : (st.raw_char || top?.char || '?');
      const pct = top ? Math.round((top.prob || 0) * 100) : 0;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'hist-pill' + (i === this.selectedIdx ? ' active' : '');
      if (st.ref_char) {
        const refCh = st.ref_char === ' ' ? '␣' : st.ref_char;
        const rawCh = st.raw_char === ' ' ? '␣' : st.raw_char;
        btn.classList.add(refCh === rawCh ? 'ok' : 'err');
      }
      btn.innerHTML = `<span class="hp-ch">${ch}</span><span class="hp-p">${pct}%</span>`;
      btn.title = `#${i + 1}: Top-1 '${ch}' (${pct}%)` + (st.ref_char ? ` · Target '${st.ref_char === ' ' ? '␣' : st.ref_char}'` : '');
      btn.addEventListener('click', () => this.selectStep(i));
      pills.push(btn);
    }
    this.historyEl.replaceChildren(...pills);
  }
}
