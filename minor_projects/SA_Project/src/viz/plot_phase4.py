"""Generate print-sized Phase 4 figures (PDF + PNG) from verified JSON artifacts."""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import to_rgba
from matplotlib.patches import FancyBboxPatch, Patch
from matplotlib.transforms import offset_copy
import numpy as np


ROOT = Path(__file__).resolve().parents[2]
ARTIFACT_DIR = ROOT / "research" / "artifacts" / "phase4"
OUT_DIR = ROOT / "assets" / "figures"

# Muted palette: blue family = ours, one hue per baseline family
ACCENT = "#1F5FAD"        # SupCon (ours)
ACCENT_LIGHT = "#7FA7D9"  # SupCon + LoRA / second variant of ours
TEAL = "#2A9D8F"          # CQT-120
SKY = "#6BAED6"           # STFT
INDIGO = "#5E4FA2"        # Sinc1D
DSP = "#5A9E6F"           # Classic DSP
SCRATCH = "#E08A3C"       # Scratch CNN
SSL = "#C75B6B"           # Frozen BEATs
SSL_LIGHT = "#E3A1AA"     # Frozen WavLM
NAIVE = "#8E6BB8"         # Naive CE control
GRAY = "#9E9E9E"          # Raw1D / neutral
GRID = "#EBEBEB"

TITLE_KW = {"loc": "left", "fontsize": 8.5, "fontweight": "normal", "color": "#111111", "pad": 6}


def load_json(name: str) -> dict:
    return json.loads((ARTIFACT_DIR / name).read_text())


def configure_style() -> None:
    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"],
            "font.size": 7.5,
            "axes.labelsize": 7.5,
            "xtick.labelsize": 7.0,
            "ytick.labelsize": 7.0,
            "legend.fontsize": 7.0,
            "axes.edgecolor": "#999999",
            "axes.linewidth": 0.6,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "xtick.color": "#666666",
            "ytick.color": "#666666",
            "xtick.major.size": 2.5,
            "ytick.major.size": 2.5,
            "xtick.major.width": 0.6,
            "ytick.major.width": 0.6,
            "axes.labelcolor": "#333333",
            "text.color": "#222222",
            "legend.frameon": False,
            "lines.linewidth": 1.2,
            "lines.markersize": 3.0,
            "hatch.linewidth": 0.6,
            "pdf.fonttype": 42,
            "axes.facecolor": "white",
            "figure.facecolor": "white",
            "savefig.facecolor": "white",
        }
    )


def save_both(fig: plt.Figure, stem: str) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for ext in ("pdf", "png"):
        kwargs = {"bbox_inches": "tight", "pad_inches": 0.03}
        if ext == "png":
            kwargs["dpi"] = 300
        fig.savefig(OUT_DIR / f"{stem}.{ext}", **kwargs)
    plt.close(fig)


def y_grid(ax: plt.Axes) -> None:
    ax.set_axisbelow(True)
    ax.grid(axis="y", color=GRID, linewidth=0.6)


def spread_labels(ys: list[float], min_gap: float) -> list[float]:
    """Sort values, push neighbors apart by at least min_gap, return in original order."""
    indexed = sorted(enumerate(ys), key=lambda item: item[1])
    placed: list[tuple[int, float]] = []
    for orig_idx, val in indexed:
        y_adj = float(val)
        if placed and y_adj - placed[-1][1] < min_gap:
            y_adj = placed[-1][1] + min_gap
        placed.append((orig_idx, y_adj))
    out = [0.0] * len(ys)
    for orig_idx, y_adj in placed:
        out[orig_idx] = y_adj
    return out


def extract_curve(block: dict, ks: list[int]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    xs, means, stds = [], [], []
    for i, k in enumerate(ks):
        if str(k) in block:
            xs.append(i)
            means.append(block[str(k)]["top1"]["mean"] * 100.0)
            stds.append(block[str(k)]["top1"]["std"] * 100.0)
    return np.array(xs), np.array(means), np.array(stds)


def hbar_pair(ax: plt.Axes, y: float, clean: float, noisy: float, color: str, h: float) -> None:
    """Solid bar for clean accuracy, light hatched bar for noisy accuracy."""
    ax.barh(y + h / 2, clean, height=h, color=color, linewidth=0)
    ax.barh(y - h / 2, noisy, height=h, facecolor=to_rgba(color, 0.28), edgecolor=color, hatch="//////", linewidth=0)


# ----------------------------------------------------------------------------- Fig 1

def plot_fig1() -> None:
    dsp = load_json("dsp_baselines.json")
    scratch = load_json("scratch_dl.json")
    beats = load_json("ssl_beats.json")
    mel = load_json("ablation_front_mel_eval_m2_air.json")
    lodo_lap = load_json("lodo_supcon_skaid_1749405175802.json")
    lodo_desk = load_json("lodo_supcon_skaid_1749404117992.json")

    ks = [1, 3, 5, 10, 20]
    fig, axes = plt.subplots(1, 3, figsize=(6.9, 2.45))
    fig.subplots_adjust(top=0.80, wspace=0.28)

    def lodo_series(sup: dict, dev: str) -> list:
        return [
            ("SupCon (ours)", sup["results"]["cosine_proto"], ACCENT, 1.8, True),
            ("SupCon + LoRA", sup["results"]["lora_ft"], ACCENT_LIGHT, 1.8, False),
            ("Classic DSP", dsp["lodo"][dev]["raw"]["combined_dsp__ridge"], DSP, 1.2, False),
            ("Scratch CNN", scratch["models"]["cnn2d_stft"]["lodo"][dev], SCRATCH, 1.2, False),
            ("Frozen BEATs", beats["lodo"][dev]["cosine_linear_probe"], SSL, 1.2, False),
        ]

    panels = [
        (axes[0], "a  Unseen laptop (LODO)", lodo_series(lodo_lap, "skaid_qt_1749405175802"),
         (2, lodo_lap["results"]["cosine_proto"]["5"]["top1"]["mean"] * 100.0, 4.0), (0, 100)),
        (axes[1], "b  Unseen desktop (LODO)", lodo_series(lodo_desk, "skaid_qt_1749404117992"),
         (2, lodo_desk["results"]["cosine_proto"]["5"]["top1"]["mean"] * 100.0, 2.8), (0, 100)),
        (axes[2], "c  Unseen MacBook Air M2", [
            ("SupCon (ours)", mel["m2_air_core36"]["cosine_linear_probe"], ACCENT, 1.8, True),
            ("SupCon + LoRA", mel["m2_air_core36"]["lora_ft"], ACCENT_LIGHT, 1.8, False),
            ("Classic DSP", dsp["m2_air_core36"]["hpf_wiener"]["log_psd_mfcc_delta__ridge"], DSP, 1.2, False),
            ("Scratch CNN", scratch["models"]["cnn2d_stft"]["m2_air_core36"], SCRATCH, 1.2, False),
            ("Frozen BEATs", beats["m2_air_core36"]["cosine_linear_probe"], SSL, 1.2, False),
        ], (4, mel["m2_air_core36"]["lora_ft"]["20"]["top1"]["mean"] * 100.0, 2.5), (0, 65)),
    ]

    handles, labels = [], []
    for p_idx, (ax, title, series, callout, ylim) in enumerate(panels):
        y_grid(ax)
        for label, block, color, lw, band in series:
            xs, ys, stds = extract_curve(block, ks)
            (line,) = ax.plot(xs, ys, color=color, linewidth=lw, marker="o", markersize=3.0, label=label)
            if band:
                ax.fill_between(xs, np.clip(ys - stds, 0, 100), np.clip(ys + stds, 0, 100), color=color, alpha=0.15, linewidth=0)
            if p_idx == 0:
                handles.append(line)
                labels.append(label)
        cx, cy, dy = callout
        ax.text(cx, cy + dy, f"{cy:.0f}%", ha="center", va="bottom", fontsize=7.0, color=ACCENT)
        ax.set_title(title, **TITLE_KW)
        ax.set_xticks(range(len(ks)))
        ax.set_xticklabels([str(k) for k in ks])
        ax.set_ylim(*ylim)
        if p_idx == 0:
            ax.set_ylabel("Top-1 accuracy (%)")
        if p_idx == 1:
            ax.set_xlabel("Shots per key (k)")

    fig.legend(handles, labels, loc="upper center", bbox_to_anchor=(0.5, 1.02), ncol=5, columnspacing=1.2, handletextpad=0.45)
    save_both(fig, "fig1_fewshot_lodo")


# ----------------------------------------------------------------------------- Fig 2

def _draw_frontend_bars(ax: plt.Axes) -> None:
    mel = load_json("ablation_front_mel_eval_m2_air.json")
    cqt = load_json("ablation_front_cqt_eval_m2_air.json")
    stft = load_json("metric_supcon_stft_eval_m2_air.json")
    sinc = load_json("ablation_front_sinc1d_eval_m2_air.json")
    raw1d = load_json("ablation_front_raw1d_eval_m2_air.json")
    beats = load_json("ssl_beats.json")
    wavlm = load_json("ssl_wavlm.json")

    def lora(d: dict) -> tuple[float, float]:
        return d["m2_air_core36"]["lora_ft"]["20"]["top1"]["mean"] * 100.0, d["m2_air_pilot_taxi_full_support"]["lora_ft"]["top1"] * 100.0

    def probe(d: dict) -> tuple[float, float]:
        return d["m2_air_core36"]["cosine_linear_probe"]["20"]["top1"]["mean"] * 100.0, d["m2_air_pilot_taxi_full_support"]["cosine_linear_probe"]["top1"] * 100.0

    rows = [
        ("Mel-128", *lora(mel), ACCENT),
        ("CQT-120", *lora(cqt), TEAL),
        ("STFT", *lora(stft), SKY),
        ("Sinc1D", *lora(sinc), INDIGO),
        ("Raw1D", *lora(raw1d), GRAY),
        ("BEATs", *probe(beats), SSL),
        ("WavLM", *probe(wavlm), SSL_LIGHT),
    ]

    h = 0.38
    y = np.arange(len(rows))[::-1].astype(float)
    ax.set_axisbelow(True)
    ax.grid(axis="x", color=GRID, linewidth=0.6, linestyle="--")
    for yi, (_, clean, taxi, color) in zip(y, rows):
        hbar_pair(ax, yi, clean, taxi, color, h)
        ax.text(clean + 0.8, yi + h / 2, f"{clean:.0f}", va="center", fontsize=6.3, color="#333333")
        ax.text(taxi + 0.8, yi - h / 2, f"{taxi:.0f}", va="center", fontsize=6.3, color="#888888")
    ax.axhline(1.5, color="#DDDDDD", linewidth=0.6)
    ax.text(61.0, 1.42, "16 kHz SSL", ha="right", va="top", fontsize=6.0, color="#999999")
    ax.set_yticks(y)
    ax.set_yticklabels([r[0] for r in rows])
    ax.tick_params(axis="y", length=0)
    ax.set_xlim(0, 62)
    ax.set_ylim(-0.65, len(rows) - 0.35)
    ax.set_xlabel("Top-1 accuracy (%)")
    ax.set_title("a  Frontend: clean vs. taxi noise", **TITLE_KW)
    ax.legend(
        handles=[
            Patch(facecolor="#777777", linewidth=0, label="clean (k=20)"),
            Patch(facecolor=to_rgba("#777777", 0.28), edgecolor="#777777", hatch="//////", linewidth=0, label="real taxi"),
        ],
        loc="lower right", fontsize=6.5, handlelength=1.4, handleheight=0.8, borderaxespad=0.2,
    )


def plot_fig2() -> None:
    sinc_fft = load_json("ablation_front_sinc1d_filter_ffts.json")
    raw_fft = load_json("ablation_front_raw1d_filter_ffts.json")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(6.9, 2.55), gridspec_kw={"width_ratios": [1.0, 1.05]})
    fig.subplots_adjust(top=0.86, wspace=0.32)

    _draw_frontend_bars(ax1)

    # (b) survival curve: share of first-layer filters tuned at or above f
    sinc_f = (np.array(sinc_fft["low_hz"]) + np.array(sinc_fft["high_hz"])) / 2000.0
    raw_f = np.array(raw_fft["peak_hz"]) / 1000.0
    grid_f = np.linspace(0, 22.05, 900)
    surv_sinc = np.array([(sinc_f >= f).mean() * 100.0 for f in grid_f])
    surv_raw = np.array([(raw_f >= f).mean() * 100.0 for f in grid_f])
    at8_sinc = (sinc_f > 8.0).sum()
    at8_raw = (raw_f > 8.0).sum()

    y_grid(ax2)
    ax2.axvspan(8.0, 22.05, color="#F4F6FA", zorder=0, linewidth=0)
    ax2.fill_between(grid_f, 0, surv_sinc, where=grid_f >= 8.0, color=ACCENT, alpha=0.12, linewidth=0)
    ax2.plot(grid_f, surv_sinc, color=ACCENT, linewidth=1.6, drawstyle="steps-post")
    ax2.plot(grid_f, surv_raw, color=GRAY, linewidth=1.3, drawstyle="steps-post")
    ax2.axvline(8.0, color="#B0B0B0", linewidth=0.8, linestyle="--")

    ax2.text(8.5, 96, "16 kHz SSL cutoff (8 kHz)\neverything to the right is discarded", ha="left", va="top", fontsize=6.3, color="#777777")
    ax2.plot([8.0], [at8_sinc / 64 * 100.0], marker="o", markersize=3.6, color=ACCENT)
    ax2.text(8.6, at8_sinc / 64 * 100.0 + 3, f"{at8_sinc}/64 filters", ha="left", va="bottom", fontsize=6.8, color=ACCENT)
    ax2.text(8.6, 2.5, f"{at8_raw}/64", ha="left", va="bottom", fontsize=6.8, color="#777777")
    ax2.text(3.6, 53, "Sinc1D", fontsize=7.0, color=ACCENT, ha="left")
    ax2.text(4.3, 9, "Raw1D", fontsize=7.0, color="#777777", ha="left")

    ax2.set_xlim(0, 22.05)
    ax2.set_ylim(0, 102)
    ax2.set_xlabel("Frequency f (kHz)")
    ax2.set_ylabel("Filters tuned ≥ f (%)")
    ax2.set_title("b  Where learned first-layer filters sit", **TITLE_KW)

    save_both(fig, "fig2_filter_spectrum")


# ----------------------------------------------------------------------------- Fig 3

def _draw_babble_sweep(ax: plt.Axes, title: str = "a  Babble noise (MacBook Air, k=20)") -> None:
    dsp = load_json("dsp_baselines.json")
    beats = load_json("ssl_beats.json")
    stft = load_json("metric_supcon_stft_eval_m2_air.json")
    no_al = load_json("ablation_no_antileak_stft_eval_m2_air.json")

    snrs = ["clean", "15dB", "10dB", "5dB", "0dB"]
    xs = np.arange(len(snrs))

    def sweep(d: dict, key: str, mode: str = "raw") -> list[float]:
        return [d["m2_air_snr_sweep"][s][mode][key]["top1"]["mean"] * 100.0 for s in snrs]

    y_grid(ax)
    for label, ys, color, lw, ls in [
        ("SupCon, anti-leak ON", sweep(stft, "k20__cosine_linear_probe"), ACCENT, 1.8, "-"),
        ("SupCon, anti-leak OFF", sweep(no_al, "k20__cosine_linear_probe"), ACCENT_LIGHT, 1.8, "--"),
        ("Classic DSP + Wiener", sweep(dsp, "k20__ridge", "hpf_wiener"), DSP, 1.2, "-"),
        ("Frozen BEATs", sweep(beats, "k20__cosine_linear_probe"), SSL, 1.2, "-"),
    ]:
        ax.plot(xs, ys, color=color, linewidth=lw, linestyle=ls, marker="o", markersize=3.0, label=label)
    ax.set_xticks(xs)
    ax.set_xticklabels(["Clean", "15", "10", "5", "0"])
    ax.set_ylim(0, 40)
    ax.set_xlabel("SNR (dB)")
    ax.set_ylabel("Top-1 accuracy (%)")
    ax.set_title(title, **TITLE_KW)
    ax.legend(loc="upper right", fontsize=6.6, handletextpad=0.45, handlelength=1.8)


def plot_fig3() -> None:
    dsp = load_json("dsp_baselines.json")
    scratch = load_json("scratch_dl.json")
    beats = load_json("ssl_beats.json")
    mel = load_json("ablation_front_mel_eval_m2_air.json")
    cqt = load_json("ablation_front_cqt_eval_m2_air.json")
    sinc = load_json("ablation_front_sinc1d_eval_m2_air.json")
    raw1d = load_json("ablation_front_raw1d_eval_m2_air.json")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(6.9, 2.5))
    fig.subplots_adjust(top=0.86, wspace=0.55)

    _draw_babble_sweep(ax1)

    rows = [
        ("Mel-128 + LoRA", mel["m2_air_pilot_taxi_full_support"]["lora_ft"]["top1"], ACCENT),
        ("CQT-120 + LoRA", cqt["m2_air_pilot_taxi_full_support"]["lora_ft"]["top1"], TEAL),
        ("Sinc1D + LoRA", sinc["m2_air_pilot_taxi_full_support"]["lora_ft"]["top1"], INDIGO),
        ("Scratch CNN", scratch["models"]["cnn2d_stft"]["m2_air_pilot_taxi_full_support"]["top1"], SCRATCH),
        ("Classic DSP + Wiener", dsp["m2_air_pilot_taxi_full_support"]["hpf_wiener"]["combined_dsp__ridge"]["top1"], DSP),
        ("Raw1D + LoRA", raw1d["m2_air_pilot_taxi_full_support"]["lora_ft"]["top1"], GRAY),
        ("Frozen BEATs", beats["m2_air_pilot_taxi_full_support"]["cosine_linear_probe"]["top1"], SSL),
    ]
    rows = sorted(((n, v * 100.0, c) for n, v, c in rows), key=lambda r: r[1])
    y2 = np.arange(len(rows))
    ax2.set_axisbelow(True)
    ax2.grid(axis="x", color=GRID, linewidth=0.6, linestyle="--")
    ax2.barh(y2, [r[1] for r in rows], height=0.6, color=[r[2] for r in rows], linewidth=0, alpha=0.92)
    for yi, (_, val, _) in enumerate(rows):
        ax2.text(val + 0.7, yi, f"{val:.0f}%", va="center", fontsize=6.6, color="#444444")
    ax2.set_yticks(y2)
    ax2.set_yticklabels([r[0] for r in rows])
    ax2.tick_params(axis="y", length=0)
    ax2.set_xlim(0, 45)
    ax2.set_xticks([0, 10, 20, 30, 40])
    ax2.set_xlabel("Top-1 accuracy (%)")
    ax2.set_title("b  Real taxi recording", **TITLE_KW)

    save_both(fig, "fig3_noise_robustness")


# ----------------------------------------------------------------------------- Fig 4

def draw_diff_line(ax: plt.Axes, x: float, y: float, label: str, hyp: str, ref: str, fs: float, label_color: str) -> None:
    """Draw a monospace hypothesis with characters that differ from ref in red (axes coords)."""
    ax.text(x, y, label, transform=ax.transAxes, fontsize=fs, color=label_color, family="DejaVu Sans Mono", va="baseline")
    base = offset_copy(ax.transAxes, fig=ax.figure, x=6.2 * 0.602 * fs, y=0, units="points")
    for i, ch in enumerate(hyp):
        wrong = i >= len(ref) or ch != ref[i]
        tr = offset_copy(base, fig=ax.figure, x=i * 0.602 * fs, y=0, units="points")
        ax.text(x, y, ch, transform=tr, fontsize=fs, family="DejaVu Sans Mono", va="baseline",
                color="#C0392B" if wrong else "#333333", fontweight="bold" if wrong else "normal")


def _draw_tsne_pair(ax_pre: plt.Axes, ax_post: plt.Axes, key_x: dict[str, float],
                    pre: dict, post: dict, s: float = 5.0, box_aspect: float = 0.8,
                    note_y: float = -0.13, pre_title: str | None = None) -> None:
    import matplotlib.patheffects as pe

    t_pre = pre_title if pre_title is not None else f"a  Before adaptation ({pre['n_points']} queries)"
    for ax, block, title in [
        (ax_pre, pre, t_pre),
        (ax_post, post, "b  After k=20 LoRA"),
    ]:
        cvals = np.array([key_x.get(lbl, 4.5) for lbl in block["labels"]])
        ax.scatter(block["x"], block["y"], c=cvals, cmap="viridis", s=s, alpha=0.8, edgecolors="none")
        for sp in ax.spines.values():
            sp.set_visible(True)
            sp.set_color("#C8C8C8")
            sp.set_linewidth(0.6)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_xlabel("t-SNE 1", fontsize=6.3, color="#888888", labelpad=2)
        ax.set_ylabel("t-SNE 2", fontsize=6.3, color="#888888", labelpad=2)
        ax.set_box_aspect(box_aspect)
        ax.set_title(title, **TITLE_KW)

    post_lbl = np.array(post["labels"])
    for ch in ["q", "p", "a", "l", "z", "m"]:
        mask = post_lbl == ch
        if mask.any():
            ax_post.text(
                float(np.median(np.array(post["x"])[mask])), float(np.median(np.array(post["y"])[mask])), ch.upper(),
                fontsize=6.8, fontweight="bold", ha="center", va="center", color="black",
                path_effects=[pe.withStroke(linewidth=2.0, foreground="white")],
            )
    ax_post.text(1.0, note_y, "colour = key position on keyboard, left to right", transform=ax_post.transAxes,
                 ha="right", fontsize=6.0, color="#888888")


def _draw_monkeytype_cer(ax_m: plt.Axes, title: str, fs_diff: float = 5.3,
                         x0_diff: float = 0.24, y0_diff: float = 0.93, dy_diff: float = 0.062) -> None:
    mel = load_json("ablation_front_mel_eval_m2_air.json")
    cqt = load_json("ablation_front_cqt_eval_m2_air.json")
    naive = load_json("control_naive_ce_stft_eval_m2_air.json")
    scratch = load_json("scratch_dl.json")
    dsp = load_json("dsp_baselines.json")
    dsp_mt = load_json("dsp_monkeytype_decode.json")

    y_grid(ax_m)

    def stages(full_top1: float, dec: dict) -> list[float]:
        return [(1.0 - full_top1) * 100.0] + [dec[s]["cer"] * 100.0 for s in ("raw_argmax", "beam_char_3gram", "beam_open_dict_lm")]

    cqt_dec = cqt["m2_air_monkeytype"]["lora_ft_full"]["decoding"]
    lines = [
        ("Classic DSP", stages(dsp["m2_air_core36_full_support"]["hpf_wiener"]["combined_dsp__ridge"]["top1"], dsp_mt), DSP, 1.2),
        ("Naive CE", stages(naive["m2_air_core36_full_support"]["lora_ft"]["top1"], naive["m2_air_monkeytype"]["lora_ft_full"]["decoding"]), NAIVE, 1.2),
        ("Scratch CNN", stages(scratch["models"]["cnn2d_stft"]["m2_air_core36_full_support"]["top1"], scratch["models"]["cnn2d_stft"]["m2_air_monkeytype"]["decoding"]), SCRATCH, 1.2),
        ("SupCon Mel-128", stages(mel["m2_air_core36_full_support"]["lora_ft"]["top1"], mel["m2_air_monkeytype"]["lora_ft_full"]["decoding"]), ACCENT_LIGHT, 1.5),
        ("SupCon CQT-120", stages(cqt["m2_air_core36_full_support"]["lora_ft"]["top1"], cqt_dec), ACCENT, 1.9),
    ]
    xs = np.arange(4)
    ax_m.axvspan(-0.35, 0.5, color="#F6F6F6", linewidth=0, zorder=0)
    for name, ys, color, lw in lines:
        ax_m.plot(xs, ys, color=color, linewidth=lw, marker="o", markersize=3.0, zorder=3)

    finals = [ys[-1] for _, ys, _, _ in lines]
    for (name, ys, color, _), adj in zip(lines, spread_labels(finals, min_gap=3.8)):
        ax_m.text(3.12, adj, f"{ys[-1]:.1f}  {name}", ha="left", va="center", fontsize=6.1,
                  color=color if color not in (ACCENT_LIGHT,) else "#5A86BF")

    ax_m.set_xticks(xs)
    ax_m.set_xticklabels(["isolated\nkeys", "raw\nargmax", "+ char\n3-gram", "+ lexicon\nLM"], fontsize=6.3)
    ax_m.set_xlim(-0.35, 4.65)
    ax_m.set_ylim(0, 62)
    ax_m.spines["bottom"].set_bounds(-0.35, 3.0)
    ax_m.set_ylabel("Error rate (%)")
    ax_m.set_title(title, **TITLE_KW)

    refs = cqt_dec["raw_argmax"]["sample_refs"]
    idx = 1
    ref = refs[idx]
    ax_m.text(x0_diff, y0_diff + 0.005, "example (SupCon CQT-120)", transform=ax_m.transAxes, fontsize=5.6, color="#999999", va="bottom")
    for j, (lab, key) in enumerate([("raw  ", "raw_argmax"), ("3gram", "beam_char_3gram"), ("LM   ", "beam_open_dict_lm")]):
        draw_diff_line(ax_m, x0_diff, y0_diff - (j + 1) * dy_diff, lab, cqt_dec[key]["sample_hyps"][idx], ref, fs_diff, "#999999")


def _qwerty_coords() -> tuple[list[list[str]], dict[str, float]]:
    qwerty_rows = [list("1234567890"), list("qwertyuiop"), list("asdfghjkl"), list("zxcvbnm")]
    key_x = {}
    for r_i, row in enumerate(qwerty_rows):
        for c_i, ch in enumerate(row):
            key_x[ch] = c_i + [0.0, 0.5, 0.75, 1.25][r_i]
    return qwerty_rows, key_x


def plot_fig4() -> None:
    mel = load_json("ablation_front_mel_eval_m2_air.json")
    diag = mel["diagnostics"]
    pre, post, cm_info = diag["tsne_pre_adapt"], diag["tsne_post_lora_k20"], diag["confusion_lora_k20_draw0"]
    qwerty_rows, key_x = _qwerty_coords()

    fig, axes = plt.subplots(2, 2, figsize=(6.9, 5.5))
    fig.subplots_adjust(hspace=0.42, wspace=0.28)

    _draw_tsne_pair(axes[0, 0], axes[0, 1], key_x, pre, post, s=5.0, box_aspect=0.8, note_y=-0.13)
    axes[0, 1].set_title("b  After k=20 LoRA (same queries)", **TITLE_KW)

    # (c) per-key accuracy on the keyboard (original keycap style)
    ax_q = axes[1, 0]
    mat = np.array(cm_info["matrix"], dtype=np.float64)
    key_acc = {ch: (mat[i, i] / mat[i].sum() * 100.0 if mat[i].sum() > 0 else 0.0) for i, ch in enumerate(cm_info["classes"])}
    for r_i, row in enumerate(qwerty_rows):
        off = [0.0, 0.45, 0.75, 1.25][r_i]
        y_pos = 3 - r_i
        for c_i, ch in enumerate(row):
            norm_v = np.clip(key_acc.get(ch, 0.0) / 100.0, 0.0, 1.0)
            ax_q.add_patch(FancyBboxPatch(
                (c_i + off, y_pos), 0.86, 0.82, boxstyle="round,pad=0.04,rounding_size=0.12",
                facecolor=plt.cm.YlGnBu(0.12 + 0.82 * norm_v), edgecolor="#555555", linewidth=0.6,
            ))
            txt_col = "white" if norm_v > 0.56 else "#111111"
            ax_q.text(c_i + off + 0.43, y_pos + 0.52, ch.upper(), ha="center", va="center", fontsize=7.2, color=txt_col)
            ax_q.text(c_i + off + 0.43, y_pos + 0.20, f"{key_acc.get(ch, 0.0):.0f}", ha="center", va="center", fontsize=5.6, color=txt_col)
    ax_q.set_xlim(-0.2, 10.45)
    ax_q.set_ylim(-0.55, 4.05)
    ax_q.set_aspect("equal")
    ax_q.axis("off")
    ax_q.set_title("c  Per-key accuracy, % (k=20)", **TITLE_KW)
    ax_q.text(5.0, -0.32, f"{cm_info['neighbor_le_1p5_error_rate'] * 100:.0f}% of errors land on a neighbouring key",
              ha="center", va="center", fontsize=6.3, color="#777777")

    _draw_monkeytype_cer(axes[1, 1], "d  From keystrokes to text (CER, Monkeytype)")
    save_both(fig, "fig4_diagnostics_monkeytype")


def plot_proposal_fig2() -> None:
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(6.9, 2.38), gridspec_kw={"width_ratios": [1.05, 1.0]})
    fig.subplots_adjust(top=0.86, wspace=0.34)
    _draw_frontend_bars(ax1)
    _draw_babble_sweep(ax2, title="b  Babble noise (MacBook Air, k=20)")
    save_both(fig, "proposal_fig2_frontend_babble")


def plot_proposal_fig3() -> None:
    mel = load_json("ablation_front_mel_eval_m2_air.json")
    diag = mel["diagnostics"]
    pre, post = diag["tsne_pre_adapt"], diag["tsne_post_lora_k20"]
    _, key_x = _qwerty_coords()

    fig, axes = plt.subplots(1, 3, figsize=(6.9, 2.25), gridspec_kw={"width_ratios": [1.0, 1.0, 1.80]})
    fig.subplots_adjust(top=0.84, bottom=0.18, wspace=0.28)
    _draw_tsne_pair(axes[0], axes[1], key_x, pre, post, s=4.0, box_aspect=1.0, note_y=-0.18,
                    pre_title="a  Before adaptation")
    _draw_monkeytype_cer(axes[2], "c  Keystrokes to text (CER, Monkeytype)", fs_diff=4.4, x0_diff=0.29, y0_diff=0.93, dy_diff=0.068)
    save_both(fig, "proposal_fig3_tsne_decoding")


def main() -> None:
    configure_style()
    plot_fig1()
    plot_fig2()
    plot_fig3()
    plot_fig4()
    plot_proposal_fig2()
    plot_proposal_fig3()
    print(f"Generated 6 figures (PDF + PNG) in {OUT_DIR}")


if __name__ == "__main__":
    main()
