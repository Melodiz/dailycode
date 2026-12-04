// Interactive left-to-right animated SVG Beam Search Trellis visualizer.
// Auto-focuses the latest ~11-13 keystrokes with smooth pan, glowing winning path,
// active top-6 competitors, dashed pruned dead-ends with x, and exact Acoustic+LM=Total tooltip.

const SVG_NS = 'http://www.w3.org/2000/svg';

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  return node;
}

function fmtChar(ch) {
  return ch === ' ' ? '␣' : ch;
}

function fmtScore(v) {
  if (typeof v !== 'number' || Number.isNaN(v)) return '—';
  return (v >= 0 ? '+' : '') + v.toFixed(2);
}

export class BeamTrellisViz {
  constructor(containerEl, tooltipEl, inspectorEl) {
    this.container = containerEl;
    this.tooltip = tooltipEl;
    this.inspector = inspectorEl;
    this.mode = 'dict_lm'; // 'dict_lm' | 'char_3gram'
    this.steps = [];       // array of server step objects (each containing dict_lm and char_3gram)
    this.finalOverride = null; // optional finalized winning_path_ids per mode
    this.windowCols = 11;
    this.panOffset = 0; // 0 = pinned to latest right edge
    this.pinnedNode = null;

    this.svg = svgEl('svg', { class: 'beam-svg', preserveAspectRatio: 'none' });
    this.defs = svgEl('defs');
    this._buildDefs();
    this.svg.appendChild(this.defs);
    this.rootG = svgEl('g');
    this.svg.appendChild(this.rootG);
    this.container.replaceChildren(this.svg);

    this.container.addEventListener('wheel', e => {
      if (this.steps.length <= this.windowCols) return;
      const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
      if (Math.abs(delta) < 2) return;
      e.preventDefault();
      const maxPan = Math.max(0, this.steps.length - this.windowCols);
      this.panOffset = Math.max(0, Math.min(maxPan, this.panOffset + (delta > 0 ? -1 : 1)));
      this.render();
    }, { passive: false });

    this.container.addEventListener('mouseleave', () => {
      if (!this.pinnedNode) this._hideTooltip();
    });

    new ResizeObserver(() => this.render()).observe(this.container);
  }

  _buildDefs() {
    const glow = svgEl('filter', { id: 'win-glow', x: '-30%', y: '-30%', width: '160%', height: '160%' });
    const blur = svgEl('feGaussianBlur', { stdDeviation: '2.6', result: 'blur' });
    const merge = svgEl('feMerge');
    merge.appendChild(svgEl('feMergeNode', { in: 'blur' }));
    merge.appendChild(svgEl('feMergeNode', { in: 'SourceGraphic' }));
    glow.appendChild(blur);
    glow.appendChild(merge);
    this.defs.appendChild(glow);
  }

  setMode(mode) {
    this.mode = mode === 'char_3gram' ? 'char_3gram' : 'dict_lm';
    this.pinnedNode = null;
    this._hideTooltip();
    this.render();
  }

  reset() {
    this.steps = [];
    this.finalOverride = null;
    this.panOffset = 0;
    this.pinnedNode = null;
    this._hideTooltip();
    if (this.inspector) {
      this.inspector.textContent = 'Hover/click node: Ac + LM = Total';
    }
    this.render();
  }

  pushStep(stepObj) {
    this.steps.push(stepObj);
    this.finalOverride = null;
    this.panOffset = 0; // auto-follow newest keystroke
    this.render();
  }

  setSteps(stepList, finalOverride = null) {
    this.steps = Array.isArray(stepList) ? [...stepList] : [];
    this.finalOverride = finalOverride;
    this.panOffset = 0;
    this.render();
  }

  setFinalOverride(finalOverride) {
    this.finalOverride = finalOverride;
    this.render();
  }

  _showTooltip(nodeData, isPruned, evt) {
    if (!this.tooltip) return;
    const textPreview = isPruned
      ? `${nodeData.committed ? nodeData.committed + ' ' : ''}${nodeData.prefix}`
      : nodeData.text || nodeData.prefix || fmtChar(nodeData.char);

    const statusBadge = isPruned
      ? `<span class="tt-badge pruned">${nodeData.reason === 'invalid_prefix' ? 'PRUNED · INVALID PREFIX' : 'PRUNED · LOW SCORE'}</span>`
      : nodeData.isWinner
        ? `<span class="tt-badge winner">RANK #1 · WINNING PATH</span>`
        : `<span class="tt-badge active">ACTIVE BEAM #${nodeData.rank}</span>`;

    const stepDelta = !isPruned && typeof nodeData.step_acoustic_lp === 'number'
      ? `<div class="tt-row muted"><span>Step Δ</span><span>Ac ${fmtScore(nodeData.step_acoustic_lp)} · LM ${fmtScore(nodeData.step_lm_lp)}</span></div>`
      : '';

    this.tooltip.innerHTML = `
      <div class="tt-head">${statusBadge}</div>
      <div class="tt-hyp">${this._escapeHtml(textPreview)}</div>
      <div class="tt-eq">
        <span>Ac <b>${fmtScore(nodeData.acoustic_lp)}</b></span>
        <span>+</span>
        <span>LM <b>${fmtScore(nodeData.lm_lp)}</b></span>
        <span>=</span>
        <span class="tt-tot"><b>${fmtScore(nodeData.total_score)}</b></span>
      </div>
      ${stepDelta}
    `;
    this.tooltip.hidden = false;

    if (this.inspector) {
      this.inspector.innerHTML =
        `<code>${this._escapeHtml(textPreview.slice(-26))}</code> · ` +
        `Ac <b>${fmtScore(nodeData.acoustic_lp)}</b> + LM <b>${fmtScore(nodeData.lm_lp)}</b> = ` +
        `<b>${fmtScore(nodeData.total_score)}</b>`;
    }

    const rect = this.container.getBoundingClientRect();
    const x = Math.min(rect.width - 250, Math.max(8, evt.clientX - rect.left + 12));
    const y = Math.min(rect.height - 110, Math.max(8, evt.clientY - rect.top - 12));
    this.tooltip.style.left = `${x}px`;
    this.tooltip.style.top = `${y}px`;
  }

  _hideTooltip() {
    if (this.tooltip) this.tooltip.hidden = true;
  }

  _escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  render() {
    const rect = this.container.getBoundingClientRect();
    const W = Math.max(320, Math.floor(rect.width));
    const H = Math.max(180, Math.floor(rect.height));
    this.svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    this.rootG.replaceChildren();

    if (!this.steps.length) {
      const txt = svgEl('text', {
        x: W / 2,
        y: H / 2,
        'text-anchor': 'middle',
        fill: '#64748b',
        'font-size': '12',
        'font-family': 'ui-monospace, SFMono-Regular, Menlo, monospace',
      });
      txt.textContent = 'Awaiting acoustic clicks — live surviving beams & pruned dead-ends appear here';
      this.rootG.appendChild(txt);
      return;
    }

    // Determine visible column window (auto-focus latest 10-13 steps based on width)
    this.windowCols = Math.max(8, Math.min(13, Math.floor((W - 44) / 76)));
    const total = this.steps.length;
    const endIdx = Math.max(1, total - this.panOffset);
    const startIdx = Math.max(0, endIdx - this.windowCols);
    const visCount = endIdx - startIdx;

    // Resolve winning path IDs & ancestor nodes from latest step (or finalized override)
    const latestStep = this.steps[total - 1];
    const latestMode = latestStep[this.mode];
    const override = this.finalOverride?.[this.mode];
    const winIds = new Set(override?.winning_path_ids || latestMode.winning_path_ids || []);
    const ancestorMap = override?.ancestor_nodes || latestMode.ancestor_nodes || {};

    const topHeaderH = 44; // Top-3 acoustic candidate strip
    const padX = 28;
    const padBot = 14;
    const colSpan = visCount > 1 ? (W - padX * 2) / Math.max(visCount - 1, 1) : 0;
    const colX = ci => (visCount === 1 ? W * 0.25 : padX + ci * colSpan);

    // Subtle acoustic header separator
    this.rootG.appendChild(svgEl('line', {
      x1: 6, y1: topHeaderH, x2: W - 6, y2: topHeaderH,
      stroke: 'rgba(148,163,184,0.16)', 'stroke-width': 1,
    }));

    // Build layout positions per visible column
    const bodyTop = topHeaderH + 12;
    const bodyH = Math.max(90, H - bodyTop - padBot);
    const activeRows = 6;
    const prunedZoneTop = bodyTop + bodyH * 0.72;
    const activeZoneH = bodyH * 0.66;
    const prunedZoneH = bodyH * 0.28;

    const nodePos = new Map(); // id -> { x, y, data, isWinner }
    const colRenderData = [];

    for (let ci = 0; ci < visCount; ci++) {
      const stepIdx = startIdx + ci;
      const st = this.steps[stepIdx];
      const md = st[this.mode];
      const x = colX(ci);

      // Vertical column hairline
      this.rootG.appendChild(svgEl('line', {
        x1: x, y1: topHeaderH, x2: x, y2: H - 6,
        stroke: 'rgba(148,163,184,0.08)', 'stroke-width': 1,
      }));

      // Top-3 acoustic candidates column header
      const ac = md.top3_acoustic || st.top3_acoustic || [];
      ac.slice(0, 3).forEach((cand, r) => {
        const y = 12 + r * 12;
        const t = svgEl('text', {
          x,
          y,
          'text-anchor': 'middle',
          fill: r === 0 ? '#34d399' : r === 1 ? '#38bdf8' : '#94a3b8',
          'font-size': r === 0 ? '10.5' : '9',
          'font-weight': r === 0 ? '700' : '500',
          'font-family': 'ui-monospace, SFMono-Regular, Menlo, monospace',
        });
        t.textContent = `${fmtChar(cand.char)} ${Math.round(cand.prob * 100)}%`;
        this.rootG.appendChild(t);
      });

      // Collect visible surviving beams; if winning ancestor at this step wasn't in top-6, include it cleanly
      const beams = [...(md.beams || [])];
      const presentIds = new Set(beams.map(b => b.id));
      for (const anc of Object.values(ancestorMap)) {
        if (anc.t === stepIdx && winIds.has(anc.id) && !presentIds.has(anc.id)) {
          beams.push({ ...anc, rank: 7 });
          presentIds.add(anc.id);
        }
      }

      const placedBeams = beams.map((b, bi) => {
        const rowSlot = Math.min(activeRows - 1, bi);
        const y = bodyTop + 10 + (rowSlot / Math.max(activeRows - 1, 1)) * (activeZoneH - 20);
        const isWinner = winIds.has(b.id);
        const info = { x, y, data: { ...b, isWinner }, isWinner };
        nodePos.set(b.id, info);
        return info;
      });

      const pruned = (md.pruned || []).slice(0, 3).map((p, pi) => {
        const y = prunedZoneTop + 8 + (pi / Math.max(2, 1)) * Math.max(12, prunedZoneH - 16);
        return { x, y, data: p };
      });

      colRenderData.push({ stepIdx, x, placedBeams, pruned });
    }

    // Layer 1: Pruned dashed edges
    const prunedEdgeG = svgEl('g', { class: 'edges-pruned' });
    const activeEdgeG = svgEl('g', { class: 'edges-active' });
    const winEdgeG = svgEl('g', { class: 'edges-win' });
    this.rootG.append(prunedEdgeG, activeEdgeG, winEdgeG);

    const drawCurve = (parentPos, childPos, group, attrs) => {
      const dx = (childPos.x - parentPos.x) * 0.52;
      const d = `M ${parentPos.x} ${parentPos.y} C ${parentPos.x + dx} ${parentPos.y}, ${childPos.x - dx} ${childPos.y}, ${childPos.x} ${childPos.y}`;
      group.appendChild(svgEl('path', { d, fill: 'none', ...attrs }));
    };

    for (let ci = 0; ci < colRenderData.length; ci++) {
      const col = colRenderData[ci];
      const prevX = ci > 0 ? colRenderData[ci - 1].x : Math.max(4, col.x - 36);

      for (const p of col.pruned) {
        const parent = nodePos.get(p.data.parent_id);
        const from = parent || { x: prevX, y: p.y - 16 };
        const isInv = p.data.reason === 'invalid_prefix';
        drawCurve(from, p, prunedEdgeG, {
          stroke: isInv ? 'rgba(248, 113, 113, 0.58)' : 'rgba(148, 163, 184, 0.28)',
          'stroke-width': isInv ? 1.35 : 1.0,
          'stroke-dasharray': '4 3',
        });
      }

      for (const b of col.placedBeams) {
        const parent = nodePos.get(b.data.parent_id);
        const from = parent || (ci === 0 ? { x: Math.max(4, col.x - 24), y: b.y } : null);
        if (!from) continue;

        if (b.isWinner && (!parent || parent.isWinner)) {
          drawCurve(from, b, winEdgeG, {
            stroke: '#34d399',
            'stroke-width': 2.8,
            filter: 'url(#win-glow)',
            'stroke-linecap': 'round',
          });
        } else {
          drawCurve(from, b, activeEdgeG, {
            stroke: b.data.rank <= 3 ? 'rgba(56, 189, 248, 0.45)' : 'rgba(100, 116, 139, 0.30)',
            'stroke-width': b.data.rank <= 3 ? 1.45 : 1.0,
          });
        }
      }
    }

    // Layer 2: Pruned nodes + Active nodes + Winning nodes (painted in z-order)
    const nodeG = svgEl('g', { class: 'beam-nodes' });
    this.rootG.appendChild(nodeG);

    const drawNodePill = (pos, labelText, opts, nodeData, isPruned) => {
      const g = svgEl('g', { class: 'beam-node', style: 'cursor: pointer;' });
      const textLen = Math.min(9, labelText.length);
      const pw = Math.max(24, textLen * 6.5 + 12);
      const ph = opts.h || 18;
      const rx = opts.rx || 5;

      g.appendChild(svgEl('rect', {
        x: pos.x - pw / 2,
        y: pos.y - ph / 2,
        width: pw,
        height: ph,
        rx,
        fill: opts.fill,
        stroke: opts.stroke,
        'stroke-width': opts.sw || 1.2,
        'stroke-dasharray': opts.dash || null,
        filter: opts.glow ? 'url(#win-glow)' : null,
      }));

      const txt = svgEl('text', {
        x: pos.x,
        y: pos.y + 3.5,
        'text-anchor': 'middle',
        fill: opts.textColor,
        'font-size': opts.fs || '10',
        'font-weight': opts.fw || '600',
        'font-family': 'ui-monospace, SFMono-Regular, Menlo, monospace',
      });
      txt.textContent = labelText;
      g.appendChild(txt);

      g.addEventListener('mouseenter', e => this._showTooltip(nodeData, isPruned, e));
      g.addEventListener('mousemove', e => this._showTooltip(nodeData, isPruned, e));
      g.addEventListener('click', e => {
        e.stopPropagation();
        this.pinnedNode = nodeData.id;
        this._showTooltip(nodeData, isPruned, e);
      });
      nodeG.appendChild(g);
    };

    for (const col of colRenderData) {
      // Pruned stubs (e.g. "xutt ×", "oor ×")
      for (const p of col.pruned) {
        const isInv = p.data.reason === 'invalid_prefix';
        const rawPref = (p.data.prefix || fmtChar(p.data.char)).slice(-6);
        const lbl = `${rawPref} ×`;
        drawNodePill(p, lbl, {
          fill: isInv ? 'rgba(127, 29, 29, 0.55)' : 'rgba(30, 41, 59, 0.55)',
          stroke: isInv ? 'rgba(248, 113, 113, 0.85)' : 'rgba(100, 116, 139, 0.45)',
          dash: '3 2',
          textColor: isInv ? '#fca5a5' : '#94a3b8',
          h: 16,
          fs: '9.2',
          fw: '600',
        }, p.data, true);
      }

      // Non-winning active beams
      for (const b of col.placedBeams) {
        if (b.isWinner) continue;
        const lbl = b.data.char === ' '
          ? `${(b.data.committed.split(' ').pop() || '').slice(-5)}␣`
          : (b.data.prefix || b.data.char).slice(-6);
        drawNodePill(b, lbl, {
          fill: b.data.rank <= 3 ? '#132236' : '#0f1726',
          stroke: b.data.rank <= 3 ? 'rgba(56, 189, 248, 0.65)' : 'rgba(100, 116, 139, 0.42)',
          textColor: b.data.rank <= 3 ? '#bae6fd' : '#94a3b8',
          h: 17,
          fs: '9.5',
        }, b.data, false);
      }

      // Winning path node on top
      for (const b of col.placedBeams) {
        if (!b.isWinner) continue;
        const lbl = b.data.char === ' '
          ? `${(b.data.committed.split(' ').pop() || '').slice(-6)}␣`
          : (b.data.prefix || b.data.char).slice(-7);
        drawNodePill(b, lbl, {
          fill: '#064e3b',
          stroke: '#34d399',
          sw: 1.8,
          glow: true,
          textColor: '#ecfdf5',
          h: 20,
          fs: '10.5',
          fw: '700',
        }, b.data, false);
      }
    }

    // Pan indicator when scrolled back
    if (this.panOffset > 0) {
      const ind = svgEl('text', {
        x: W - 10,
        y: H - 6,
        'text-anchor': 'end',
        fill: '#38bdf8',
        'font-size': '9',
        'font-family': 'ui-monospace, SFMono-Regular, Menlo, monospace',
      });
      ind.textContent = `Showing steps ${startIdx + 1}–${endIdx} of ${total} (scroll right for latest)`;
      this.rootG.appendChild(ind);
    }
  }
}
