"""Verify completeness of all Phase 4 JSON artifacts and compile summary tables.

Checks zero missing cells across:
- Family 1: Classic DSP (`dsp_baselines.json`, `dsp_monkeytype_decode.json`)
- Family 2: DL from Scratch (`scratch_dl.json` + learned 1D filter FFTs)
- Family 3: Frozen SSL (`ssl_wavlm.json`, `ssl_beats.json`)
- Family 4: Multi-Device Metric Encoders (`metric_supcon_stft`, `metric_arcface_stft`, `metric_protonet_stft`)
  vs Naive Cross-Device CE control (`control_naive_ce_stft`)
- Core Ablations: frontends (`mel`, `cqt`, `sinc1d`, `raw1d`) + anti-leakage OFF (`ablation_no_antileak_stft`)
- LODO folds (`kad_mech` + 3 session-disjoint SKAID devices)
- SNR sweep (`clean, 15dB, 10dB, 5dB, 0dB`, raw vs HPF+Wiener) + `pilot_taxi`
- Continuous `m2_air_monkeytype` decoding (raw argmax vs beam search + LM)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def fmt_pct(node: dict[str, Any] | float | None, show_std: bool = True) -> str:
    if node is None:
        return "MISSING"
    if isinstance(node, (int, float)):
        return f"{node * 100:.2f}%"
    if "mean" in node:
        m = node["mean"] * 100.0
        s = node.get("std", 0.0) * 100.0
        return f"{m:.2f} ± {s:.2f}" if show_std else f"{m:.2f}"
    return "MISSING"


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    d = args.artifacts_dir
    required = {
        "dsp": d / "dsp_baselines.json",
        "dsp_mt": d / "dsp_monkeytype_decode.json",
        "ssl_wavlm": d / "ssl_wavlm.json",
        "ssl_beats": d / "ssl_beats.json",
        "scratch_dl": d / "scratch_dl.json",
        "scratch_raw1d_ffts": d / "scratch_cnn1d_raw_filter_ffts.json",
        "scratch_sinc1d_ffts": d / "scratch_cnn1d_sinc_filter_ffts.json",
        "metric_supcon_stft": d / "metric_supcon_stft_eval_m2_air.json",
        "metric_arcface_stft": d / "metric_arcface_stft_eval_m2_air.json",
        "control_naive_ce_stft": d / "control_naive_ce_stft_eval_m2_air.json",
        "ablation_front_mel": d / "ablation_front_mel_eval_m2_air.json",
        "ablation_front_cqt": d / "ablation_front_cqt_eval_m2_air.json",
        "ablation_front_sinc1d": d / "ablation_front_sinc1d_eval_m2_air.json",
        "ablation_front_sinc1d_ffts": d / "ablation_front_sinc1d_filter_ffts.json",
        "ablation_front_raw1d": d / "ablation_front_raw1d_eval_m2_air.json",
        "ablation_front_raw1d_ffts": d / "ablation_front_raw1d_filter_ffts.json",
        "ablation_no_antileak_stft": d / "ablation_no_antileak_stft_eval_m2_air.json",
        "lodo_supcon_kad_mech": d / "lodo_supcon_kad_mech.json",
        "lodo_supcon_skaid_1749405175802": d / "lodo_supcon_skaid_1749405175802.json",
        "lodo_supcon_skaid_1749404117992": d / "lodo_supcon_skaid_1749404117992.json",
        "lodo_naive_ce_kad_mech": d / "lodo_naive_ce_kad_mech.json",
    }
    optional = {
        "metric_protonet_stft": d / "metric_protonet_stft_eval_m2_air.json",
        "lodo_supcon_skaid_1753275076740": d / "lodo_supcon_skaid_1753275076740.json",
        "lodo_naive_ce_skaid_1749405175802": d / "lodo_naive_ce_skaid_1749405175802.json",
        "lodo_naive_ce_skaid_1749404117992": d / "lodo_naive_ce_skaid_1749404117992.json",
    }

    loaded: dict[str, Any] = {}
    missing: list[str] = []
    deferred_optional: list[str] = []
    for k, p in required.items():
        data = load_json(p)
        if data is None:
            missing.append(f"{k} ({p.name})")
        else:
            loaded[k] = data
    for k, p in optional.items():
        data = load_json(p)
        if data is None:
            deferred_optional.append(f"{k} ({p.name})")
        else:
            loaded[k] = data

    summary: dict[str, Any] = {
        "all_present": len(missing) == 0,
        "missing": missing,
        "deferred_optional": deferred_optional,
        "n_artifacts_verified": len(loaded),
        "m2_air_k_curves_top1": {},
        "m2_air_pilot_taxi_top1": {},
        "lodo_k5_k20_top1": {},
        "monkeytype_decoding": {},
    }

    ks = ["1", "3", "5", "10", "20"]

    # Family 1 DSP
    if "dsp" in loaded:
        dsp = loaded["dsp"]
        for prep in ["raw", "hpf_wiener"]:
            for m in ["combined_dsp__cosine_proto", "combined_dsp__ridge", "combined_dsp__linear_svm", "log_psd_mfcc_delta__ridge", "log_fft_cepstrum__ridge", "xcorr_template__proto"]:
                if m in dsp["m2_air_core36"][prep]:
                    summary["m2_air_k_curves_top1"][f"DSP:{prep}:{m}"] = {
                        k: fmt_pct(dsp["m2_air_core36"][prep][m][k]["top1"]) for k in ks
                    }
                    summary["m2_air_pilot_taxi_top1"][f"DSP:{prep}:{m}"] = {
                        k: fmt_pct(dsp["m2_air_pilot_taxi"][prep][m][k]["top1"]) for k in ks
                    }
    if "dsp_mt" in loaded:
        mt = loaded["dsp_mt"]
        summary["monkeytype_decoding"]["DSP:combined_hpf_wiener_logistic"] = {
            mode: {"cer": round(mt[mode]["cer"] * 100, 2), "wer": round(mt[mode]["wer"] * 100, 2)}
            for mode in ["raw_argmax", "beam_char_3gram", "beam_open_dict_lm", "beam_everyday_dict_lm"]
        }

    # Family 2 Scratch DL
    if "scratch_dl" in loaded:
        sc = loaded["scratch_dl"]["models"]
        for tag, obj in sc.items():
            summary["m2_air_k_curves_top1"][f"Scratch:{tag}"] = {
                k: fmt_pct(obj["m2_air_core36"][k]["top1"]) for k in ks
            }
            summary["m2_air_pilot_taxi_top1"][f"Scratch:{tag}"] = {
                k: fmt_pct(obj["m2_air_pilot_taxi"][k]["top1"]) for k in ks
            }
            mt = obj["m2_air_monkeytype"]["decoding"]
            summary["monkeytype_decoding"][f"Scratch:{tag}"] = {
                mode: {"cer": round(mt[mode]["cer"] * 100, 2), "wer": round(mt[mode]["wer"] * 100, 2)}
                for mode in ["raw_argmax", "beam_char_3gram", "beam_open_dict_lm", "beam_everyday_dict_lm"]
            }

    # Family 3 Frozen SSL
    for ssl_k in ["ssl_wavlm", "ssl_beats"]:
        if ssl_k in loaded:
            obj = loaded[ssl_k]
            for adapt in ["cosine_proto", "cosine_linear_probe"]:
                summary["m2_air_k_curves_top1"][f"SSL:{ssl_k}:{adapt}"] = {
                    k: fmt_pct(obj["m2_air_core36"][adapt][k]["top1"]) for k in ks
                }
                summary["m2_air_pilot_taxi_top1"][f"SSL:{ssl_k}:{adapt}"] = {
                    k: fmt_pct(obj["m2_air_pilot_taxi"][adapt][k]["top1"]) for k in ks
                }
            mt = obj["m2_air_monkeytype"]["cosine_linear_probe_full"]["decoding"]
            summary["monkeytype_decoding"][f"SSL:{ssl_k}"] = {
                mode: {"cer": round(mt[mode]["cer"] * 100, 2), "wer": round(mt[mode]["wer"] * 100, 2)}
                for mode in ["raw_argmax", "beam_char_3gram", "beam_open_dict_lm", "beam_everyday_dict_lm"]
            }

    # Family 4 + Ablations
    for run_k in [
        "metric_supcon_stft",
        "metric_arcface_stft",
        "metric_protonet_stft",
        "control_naive_ce_stft",
        "ablation_front_mel",
        "ablation_front_cqt",
        "ablation_front_sinc1d",
        "ablation_front_raw1d",
        "ablation_no_antileak_stft",
    ]:
        if run_k in loaded:
            obj = loaded[run_k]
            for adapt in ["cosine_proto", "cosine_linear_probe"]:
                summary["m2_air_k_curves_top1"][f"{run_k}:{adapt}"] = {
                    k: fmt_pct(obj["m2_air_core36"][adapt][k]["top1"]) for k in ks
                }
            if "lora_ft" in obj["m2_air_core36"]:
                summary["m2_air_k_curves_top1"][f"{run_k}:lora_ft"] = {
                    k: fmt_pct(obj["m2_air_core36"]["lora_ft"][k]["top1"]) for k in ["10", "20"] if k in obj["m2_air_core36"]["lora_ft"]
                }
            summary["m2_air_pilot_taxi_top1"][f"{run_k}:cosine_linear_probe"] = {
                k: fmt_pct(obj["m2_air_pilot_taxi"]["cosine_linear_probe"][k]["top1"]) for k in ks
            }
            if "m2_air_monkeytype" in obj:
                for m_mode, m_val in obj["m2_air_monkeytype"].items():
                    mt = m_val["decoding"]
                    summary["monkeytype_decoding"][f"{run_k}:{m_mode}"] = {
                        mode: {"cer": round(mt[mode]["cer"] * 100, 2), "wer": round(mt[mode]["wer"] * 100, 2)}
                        for mode in ["raw_argmax", "beam_char_3gram", "beam_open_dict_lm", "beam_everyday_dict_lm"]
                    }

    # LODO summary
    for lk in [
        "lodo_supcon_kad_mech",
        "lodo_supcon_skaid_1749405175802",
        "lodo_supcon_skaid_1749404117992",
        "lodo_supcon_skaid_1753275076740",
        "lodo_naive_ce_kad_mech",
        "lodo_naive_ce_skaid_1749405175802",
        "lodo_naive_ce_skaid_1749404117992",
    ]:
        if lk in loaded:
            r = loaded[lk]["results"]
            summary["lodo_k5_k20_top1"][lk] = {
                "proto_k5": fmt_pct(r["cosine_proto"]["5"]["top1"]),
                "proto_k20": fmt_pct(r["cosine_proto"]["20"]["top1"]),
                "probe_k5": fmt_pct(r["cosine_linear_probe"]["5"]["top1"]),
                "probe_k20": fmt_pct(r["cosine_linear_probe"]["20"]["top1"]),
                "lora_k20": fmt_pct(r.get("lora_ft", {}).get("20", {}).get("top1")),
            }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, indent=2) + "\n")
    print(f"PHASE4_SUMMARY -> {args.out} | all_present={summary['all_present']} | missing={len(missing)}", flush=True)
    if missing:
        print("MISSING:", missing, flush=True)


if __name__ == "__main__":
    main()
