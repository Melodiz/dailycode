"""Instrumented streaming & batch Beam Search tracer for live poster visualization.

Reuses src/eval/monkeytype_decode.py vocabularies, CharNgramLM, and metrics directly.
At every keystroke step t, emits:
- Top-3 acoustic candidates & probabilities
- Top-6 surviving beams (id, parent_id, char, prefix, committed, acoustic_lp, lm_lp, total_score, rank)
- Up to 3 notable pruned branches (parent_id, char, prefix, reason: "invalid_prefix" | "low_score")
- Exact winning_path_ids + rescued ancestor nodes so the trellis polyline never breaks.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from eval.monkeytype_decode import (  # noqa: E402
    CHAR_TO_IDX,
    IDX_TO_CHAR,
    LETTERS_26_SPACE,
    CharNgramLM,
    compute_cer_wer,
    extract_recorder_wordlists,
    load_open_english_vocab,
    log_softmax_temp,
)


class BeamResources:
    """Shared vocabularies, prefix trie set, and CharNgramLM (loaded once)."""

    def __init__(self, wordlists_js: Path | None = None) -> None:
        wl_path = wordlists_js or (ROOT / "tools" / "recorder" / "wordlists.js")
        mt_words, wb_words = extract_recorder_wordlists(wl_path) if wl_path.exists() else ([], [])

        # Everyday English lexicon (~3,003 words with smooth Zipf unigram priors, matching Phase 4)
        self.dict_vocab: dict[str, float] = load_open_english_vocab(
            extra_words=wb_words + mt_words,
            dict_paths=[Path("/nonexistent_phase4_everyday")],
        )
        self.dict_prefixes: set[str] = {""}
        for w in self.dict_vocab:
            for i in range(1, len(w) + 1):
                self.dict_prefixes.add(w[:i])

        # Open English vocabulary for Char 3-gram LM (matching monkeytype_decode.py)
        self.open_vocab: dict[str, float] = load_open_english_vocab(
            extra_words=wb_words + mt_words,
            max_words=20000,
        )
        self.char_lm = CharNgramLM(self.open_vocab)
        self.mt_words = mt_words
        self.wb_words = wb_words


@dataclass
class _DictNode:
    id: int
    parent_id: int
    t: int
    char: str
    committed: str
    prefix: str
    acoustic_lp: float
    lm_lp: float
    step_acoustic_lp: float
    step_lm_lp: float

    @property
    def total_score(self) -> float:
        return self.acoustic_lp + self.lm_lp

    @property
    def text(self) -> str:
        if self.committed and self.prefix:
            return f"{self.committed} {self.prefix}"
        if self.committed:
            return f"{self.committed} " if self.char == " " else self.committed
        return self.prefix

    def to_dict(self, rank: int) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent_id": self.parent_id,
            "t": self.t,
            "char": self.char,
            "prefix": self.prefix,
            "committed": self.committed,
            "text": self.text,
            "acoustic_lp": round(self.acoustic_lp, 3),
            "lm_lp": round(self.lm_lp, 3),
            "total_score": round(self.total_score, 3),
            "step_acoustic_lp": round(self.step_acoustic_lp, 3),
            "step_lm_lp": round(self.step_lm_lp, 3),
            "rank": rank,
        }


@dataclass
class _CharNode:
    id: int
    parent_id: int
    t: int
    char: str
    text: str
    prev2: str
    prev1: str
    acoustic_lp: float
    lm_lp: float
    step_acoustic_lp: float
    step_lm_lp: float

    @property
    def total_score(self) -> float:
        return self.acoustic_lp + self.lm_lp

    @property
    def committed(self) -> str:
        if " " not in self.text:
            return ""
        return self.text.rsplit(" ", 1)[0]

    @property
    def prefix(self) -> str:
        if " " not in self.text:
            return self.text
        return self.text.rsplit(" ", 1)[1]

    def to_dict(self, rank: int) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent_id": self.parent_id,
            "t": self.t,
            "char": self.char,
            "prefix": self.prefix,
            "committed": self.committed,
            "text": self.text,
            "acoustic_lp": round(self.acoustic_lp, 3),
            "lm_lp": round(self.lm_lp, 3),
            "total_score": round(self.total_score, 3),
            "step_acoustic_lp": round(self.step_acoustic_lp, 3),
            "step_lm_lp": round(self.step_lm_lp, 3),
            "rank": rank,
        }


class StreamingBeamTracer:
    """Maintains parallel instrumented Dict-LM and Char-3gram beam decoders step-by-step."""

    def __init__(
        self,
        resources: BeamResources,
        temperature: float = 1.4,
        dict_beam_width: int = 64,
        dict_lm_weight: float = 0.85,
        dict_word_bonus: float = 0.6,
        char_beam_width: int = 32,
        char_lm_weight: float = 0.65,
        visible_beams: int = 6,
        max_pruned: int = 3,
    ) -> None:
        self.res = resources
        self.temperature = float(temperature)
        self.dict_beam_width = dict_beam_width
        self.dict_lm_weight = dict_lm_weight
        self.dict_word_bonus = dict_word_bonus
        self.char_beam_width = char_beam_width
        self.char_lm_weight = char_lm_weight
        self.visible_beams = visible_beams
        self.max_pruned = max_pruned
        self.reset()

    def reset(self) -> None:
        self.t = 0
        self._next_id = 1
        self.raw_chars: list[str] = []
        self._logit_history: list[np.ndarray] = []

        # Dict LM state
        root_d = _DictNode(0, -1, -1, "", "", "", 0.0, 0.0, 0.0, 0.0)
        self.dict_beams: list[_DictNode] = [root_d]
        self.dict_nodes: dict[int, _DictNode] = {0: root_d}
        self.dict_visible_prev: set[int] = {0}
        self.dict_steps: list[dict[str, Any]] = []

        # Char 3-gram state
        root_c = _CharNode(0, -1, -1, "", "", " ", " ", 0.0, 0.0, 0.0, 0.0)
        self.char_beams: list[_CharNode] = [root_c]
        self.char_nodes: dict[int, _CharNode] = {0: root_c}
        self.char_visible_prev: set[int] = {0}
        self.char_steps: list[dict[str, Any]] = []

    def undo_last(self) -> list[dict[str, Any]]:
        """Pop the last keystroke and replay prior logits cleanly (<2 ms)."""
        if not self._logit_history:
            return []
        hist = self._logit_history[:-1]
        self.reset()
        return [self.step(lg) for lg in hist]

    def _alloc_id(self) -> int:
        nid = self._next_id
        self._next_id += 1
        return nid

    def _trace_chain(self, node_id: int, store: dict[int, Any]) -> tuple[list[int], dict[str, dict[str, Any]]]:
        chain: list[int] = []
        ancestors: dict[str, dict[str, Any]] = {}
        cur = node_id
        while cur > 0 and cur in store:
            chain.append(cur)
            node = store[cur]
            ancestors[str(cur)] = node.to_dict(rank=0)
            cur = node.parent_id
        chain.reverse()
        return chain, ancestors

    def step(self, logits_27: np.ndarray) -> dict[str, Any]:
        """Advance both Dict-LM and Char-3gram beam searches by one keystroke."""
        arr_1d = np.asarray(logits_27, dtype=np.float64).ravel().copy()
        self._logit_history.append(arr_1d)
        arr = arr_1d.reshape(1, -1)
        lp_t = log_softmax_temp(arr, temperature=self.temperature)[0]
        probs_t = np.exp(lp_t)

        order = np.argsort(lp_t)[::-1]
        top3_acoustic = [
            {
                "idx": int(idx),
                "char": IDX_TO_CHAR[int(idx)],
                "label": LETTERS_26_SPACE[int(idx)],
                "prob": round(float(probs_t[int(idx)]), 4),
                "log_prob": round(float(lp_t[int(idx)]), 3),
            }
            for idx in order[:3]
        ]

        raw_ch = IDX_TO_CHAR[int(order[0])]
        self.raw_chars.append(raw_ch)
        raw_text = "".join(self.raw_chars)

        dict_step = self._step_dict(lp_t, top3_acoustic)
        char_step = self._step_char(lp_t, top3_acoustic)

        self.dict_steps.append(dict_step)
        self.char_steps.append(char_step)
        self.t += 1

        probs_27_map = {LETTERS_26_SPACE[i]: round(float(probs_t[i]), 4) for i in range(len(LETTERS_26_SPACE))}

        return {
            "t": self.t - 1,
            "raw_char": raw_ch,
            "raw_text": raw_text,
            "top3_acoustic": top3_acoustic,
            "probs_27": probs_27_map,
            "dict_lm": dict_step,
            "char_3gram": char_step,
        }

    def _step_dict(self, lp_t: np.ndarray, top3_acoustic: list[dict[str, Any]]) -> dict[str, Any]:
        t = self.t
        space_id = CHAR_TO_IDX[" "]
        letter_lps = lp_t[:26]
        top_k_letters = 10
        top_l = np.argpartition(letter_lps, -top_k_letters)[-top_k_letters:]
        top_l = top_l[np.argsort(letter_lps[top_l])[::-1]]
        space_lp = float(lp_t[space_id])

        vocab = self.res.dict_vocab
        prefixes = self.res.dict_prefixes
        top3_ids = [item["idx"] for item in top3_acoustic]

        # Best node per (committed, prefix) state
        next_states: dict[tuple[str, str], _DictNode] = {}
        invalid_pruned: list[tuple[float, dict[str, Any]]] = []
        valid_candidates_from_visible: list[_DictNode] = []

        for rank_prev, parent in enumerate(self.dict_beams):
            is_vis = parent.id in self.dict_visible_prev

            # Option 1: emit space
            if parent.prefix in vocab:
                new_comm = f"{parent.committed} {parent.prefix}" if parent.committed else parent.prefix
                step_lm = self.dict_lm_weight * vocab[parent.prefix] + self.dict_word_bonus
                cand = _DictNode(
                    id=self._alloc_id(),
                    parent_id=parent.id,
                    t=t,
                    char=" ",
                    committed=new_comm,
                    prefix="",
                    acoustic_lp=parent.acoustic_lp + space_lp,
                    lm_lp=parent.lm_lp + step_lm,
                    step_acoustic_lp=space_lp,
                    step_lm_lp=step_lm,
                )
                key = (new_comm, "")
                if key not in next_states or cand.total_score > next_states[key].total_score:
                    next_states[key] = cand
                if is_vis:
                    valid_candidates_from_visible.append(cand)
            elif is_vis and space_id in top3_ids and parent.prefix != "" and rank_prev < 3:
                # Notable pruned space because prefix isn't a complete word
                ac = parent.acoustic_lp + space_lp
                invalid_pruned.append((
                    float(lp_t[space_id]) - 0.15 * rank_prev,
                    {
                        "id": self._alloc_id(),
                        "parent_id": parent.id,
                        "t": t,
                        "char": " ",
                        "prefix": parent.prefix + "␣",
                        "committed": parent.committed,
                        "acoustic_lp": round(ac, 3),
                        "lm_lp": round(parent.lm_lp, 3),
                        "total_score": round(ac + parent.lm_lp, 3),
                        "reason": "invalid_prefix",
                    },
                ))

            # Option 2: extend with letter
            for lid in top_l:
                lid_int = int(lid)
                ch = IDX_TO_CHAR[lid_int]
                npref = parent.prefix + ch
                step_ac = float(lp_t[lid_int])
                if npref in prefixes:
                    cand = _DictNode(
                        id=self._alloc_id(),
                        parent_id=parent.id,
                        t=t,
                        char=ch,
                        committed=parent.committed,
                        prefix=npref,
                        acoustic_lp=parent.acoustic_lp + step_ac,
                        lm_lp=parent.lm_lp,
                        step_acoustic_lp=step_ac,
                        step_lm_lp=0.0,
                    )
                    key = (parent.committed, npref)
                    if key not in next_states or cand.total_score > next_states[key].total_score:
                        next_states[key] = cand
                    if is_vis:
                        valid_candidates_from_visible.append(cand)
                elif is_vis and lid_int in top3_ids and rank_prev < 4:
                    # High-probability acoustic guess killed by English prefix trie!
                    ac = parent.acoustic_lp + step_ac
                    # Strongly prioritize Rank #1 parent and Rank #1 acoustic char
                    priority = step_ac - 0.35 * rank_prev + (1.2 if lid_int == top3_ids[0] else 0.0)
                    invalid_pruned.append((
                        priority,
                        {
                            "id": self._alloc_id(),
                            "parent_id": parent.id,
                            "t": t,
                            "char": ch,
                            "prefix": npref,
                            "committed": parent.committed,
                            "acoustic_lp": round(ac, 3),
                            "lm_lp": round(parent.lm_lp, 3),
                            "total_score": round(ac + parent.lm_lp, 3),
                            "reason": "invalid_prefix",
                        },
                    ))

        if not next_states:
            # Rare OOV recovery matching monkeytype_decode.py
            best_cid = int(np.argmax(lp_t))
            best_ch = IDX_TO_CHAR[best_cid]
            step_ac = float(lp_t[best_cid])
            for parent in self.dict_beams[:8]:
                if best_ch == " ":
                    new_comm = f"{parent.committed} {parent.prefix}".strip()
                    cand = _DictNode(
                        id=self._alloc_id(),
                        parent_id=parent.id,
                        t=t,
                        char=" ",
                        committed=new_comm,
                        prefix="",
                        acoustic_lp=parent.acoustic_lp + step_ac,
                        lm_lp=parent.lm_lp - 6.0,
                        step_acoustic_lp=step_ac,
                        step_lm_lp=-6.0,
                    )
                    next_states[(new_comm, "")] = cand
                else:
                    npref = parent.prefix + best_ch
                    cand = _DictNode(
                        id=self._alloc_id(),
                        parent_id=parent.id,
                        t=t,
                        char=best_ch,
                        committed=parent.committed,
                        prefix=npref,
                        acoustic_lp=parent.acoustic_lp + step_ac,
                        lm_lp=parent.lm_lp - 4.0,
                        step_acoustic_lp=step_ac,
                        step_lm_lp=-4.0,
                    )
                    next_states[(parent.committed, npref)] = cand

        ranked = sorted(next_states.values(), key=lambda n: n.total_score, reverse=True)
        self.dict_beams = ranked[: self.dict_beam_width]
        for n in self.dict_beams:
            self.dict_nodes[n.id] = n

        top_vis = self.dict_beams[: self.visible_beams]
        vis_ids = {n.id for n in top_vis}
        self.dict_visible_prev = vis_ids

        # Select up to max_pruned notable pruned branches:
        # 1) Invalid prefix dead-ends from visible parents (especially raw-argmax mismatches like "xutt x", "oor x")
        # 2) Highest-scoring low_score branches dropped outside top-6
        pruned_out: list[dict[str, Any]] = []
        seen_keys: set[tuple[int, str]] = set()

        invalid_pruned.sort(key=lambda pair: pair[0], reverse=True)
        for _, p_obj in invalid_pruned:
            k = (p_obj["parent_id"], p_obj["char"])
            if k in seen_keys:
                continue
            seen_keys.add(k)
            pruned_out.append(p_obj)
            if len(pruned_out) >= self.max_pruned:
                break

        if len(pruned_out) < self.max_pruned:
            low_cands = [n for n in valid_candidates_from_visible if n.id not in vis_ids]
            low_cands.sort(key=lambda n: n.total_score, reverse=True)
            for n in low_cands:
                k = (n.parent_id, n.char)
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                pruned_out.append({
                    "id": n.id,
                    "parent_id": n.parent_id,
                    "t": t,
                    "char": n.char,
                    "prefix": n.prefix if n.prefix else (n.committed.rsplit(" ", 1)[-1] + "␣"),
                    "committed": n.committed,
                    "acoustic_lp": round(n.acoustic_lp, 3),
                    "lm_lp": round(n.lm_lp, 3),
                    "total_score": round(n.total_score, 3),
                    "reason": "low_score",
                })
                if len(pruned_out) >= self.max_pruned:
                    break

        best = top_vis[0]
        win_ids, ancestors = self._trace_chain(best.id, self.dict_nodes)
        return {
            "t": t,
            "top3_acoustic": top3_acoustic,
            "beams": [n.to_dict(rank=i + 1) for i, n in enumerate(top_vis)],
            "pruned": pruned_out,
            "best_text": best.text,
            "winning_path_ids": win_ids,
            "ancestor_nodes": ancestors,
        }

    def _step_char(self, lp_t: np.ndarray, top3_acoustic: list[dict[str, Any]]) -> dict[str, Any]:
        t = self.t
        top_k = 8
        top_idx = np.argpartition(lp_t, -top_k)[-top_k:]
        top_idx = top_idx[np.argsort(lp_t[top_idx])[::-1]]
        lm = self.res.char_lm

        next_nodes: list[_CharNode] = []
        pruned_invalid: list[dict[str, Any]] = []
        vis_cands: list[_CharNode] = []

        for parent in self.char_beams:
            is_vis = parent.id in self.char_visible_prev
            for cid in top_idx:
                cid_int = int(cid)
                ch = IDX_TO_CHAR[cid_int]
                step_ac = float(lp_t[cid_int])
                if ch == " " and (t == 0 or parent.prev1 == " "):
                    if is_vis and cid_int == int(top_idx[0]):
                        pruned_invalid.append({
                            "id": self._alloc_id(),
                            "parent_id": parent.id,
                            "t": t,
                            "char": " ",
                            "prefix": "␣",
                            "committed": parent.committed,
                            "acoustic_lp": round(parent.acoustic_lp + step_ac, 3),
                            "lm_lp": round(parent.lm_lp, 3),
                            "total_score": round(parent.total_score + step_ac, 3),
                            "reason": "invalid_prefix",
                        })
                    continue
                step_lm = self.char_lm_weight * lm.log_prob(parent.prev2, parent.prev1, ch)
                cand = _CharNode(
                    id=self._alloc_id(),
                    parent_id=parent.id,
                    t=t,
                    char=ch,
                    text=parent.text + ch,
                    prev2=parent.prev1,
                    prev1=ch,
                    acoustic_lp=parent.acoustic_lp + step_ac,
                    lm_lp=parent.lm_lp + step_lm,
                    step_acoustic_lp=step_ac,
                    step_lm_lp=step_lm,
                )
                next_nodes.append(cand)
                if is_vis:
                    vis_cands.append(cand)

        if not next_nodes:
            best_cid = int(np.argmax(lp_t))
            best_ch = IDX_TO_CHAR[best_cid]
            step_ac = float(lp_t[best_cid])
            for parent in self.char_beams:
                next_nodes.append(_CharNode(
                    id=self._alloc_id(),
                    parent_id=parent.id,
                    t=t,
                    char=best_ch,
                    text=parent.text + best_ch,
                    prev2=parent.prev1,
                    prev1=best_ch,
                    acoustic_lp=parent.acoustic_lp + step_ac,
                    lm_lp=parent.lm_lp,
                    step_acoustic_lp=step_ac,
                    step_lm_lp=0.0,
                ))

        next_nodes.sort(key=lambda n: n.total_score, reverse=True)
        self.char_beams = next_nodes[: self.char_beam_width]
        for n in self.char_beams:
            self.char_nodes[n.id] = n

        top_vis = self.char_beams[: self.visible_beams]
        vis_ids = {n.id for n in top_vis}
        self.char_visible_prev = vis_ids

        pruned_out: list[dict[str, Any]] = pruned_invalid[: self.max_pruned]
        if len(pruned_out) < self.max_pruned:
            low_cands = [n for n in vis_cands if n.id not in vis_ids]
            low_cands.sort(key=lambda n: n.total_score, reverse=True)
            seen = {(p["parent_id"], p["char"]) for p in pruned_out}
            for n in low_cands:
                k = (n.parent_id, n.char)
                if k in seen:
                    continue
                seen.add(k)
                pruned_out.append({
                    "id": n.id,
                    "parent_id": n.parent_id,
                    "t": t,
                    "char": n.char,
                    "prefix": n.prefix if n.prefix else "␣",
                    "committed": n.committed,
                    "acoustic_lp": round(n.acoustic_lp, 3),
                    "lm_lp": round(n.lm_lp, 3),
                    "total_score": round(n.total_score, 3),
                    "reason": "low_score",
                })
                if len(pruned_out) >= self.max_pruned:
                    break

        best = top_vis[0]
        win_ids, ancestors = self._trace_chain(best.id, self.char_nodes)
        return {
            "t": t,
            "top3_acoustic": top3_acoustic,
            "beams": [n.to_dict(rank=i + 1) for i, n in enumerate(top_vis)],
            "pruned": pruned_out,
            "best_text": best.text,
            "winning_path_ids": win_ids,
            "ancestor_nodes": ancestors,
        }

    def finalize_dict(self) -> dict[str, Any]:
        """Apply end-of-phrase dictionary word completion reward/penalty (matches monkeytype_decode.py)."""
        vocab = self.res.dict_vocab
        scored: list[tuple[float, str, _DictNode]] = []
        for n in self.dict_beams:
            if n.prefix == "":
                scored.append((n.total_score - 4.0, n.committed, n))
            elif n.prefix in vocab:
                full = f"{n.committed} {n.prefix}" if n.committed else n.prefix
                bonus = self.dict_lm_weight * vocab[n.prefix] + self.dict_word_bonus
                scored.append((n.total_score + bonus, full, n))
            else:
                full = f"{n.committed} {n.prefix}" if n.committed else n.prefix
                scored.append((n.total_score - 8.0, full, n))
        scored.sort(key=lambda x: x[0], reverse=True)
        best_score, best_text, best_node = scored[0]
        win_ids, ancestors = self._trace_chain(best_node.id, self.dict_nodes)
        return {
            "best_text": best_text,
            "final_score": round(best_score, 3),
            "winning_path_ids": win_ids,
            "ancestor_nodes": ancestors,
        }

    def finalize_char(self) -> dict[str, Any]:
        best = self.char_beams[0]
        # Avoid trailing space on finalized phrase if possible
        for n in self.char_beams:
            if not n.text.endswith(" "):
                best = n
                break
        win_ids, ancestors = self._trace_chain(best.id, self.char_nodes)
        return {
            "best_text": best.text,
            "final_score": round(best.total_score, 3),
            "winning_path_ids": win_ids,
            "ancestor_nodes": ancestors,
        }


def decode_sequence_with_trace(
    logits_seq: np.ndarray,
    resources: BeamResources,
    temperature: float = 1.4,
) -> dict[str, Any]:
    """Run full instrumented decoding over a (T, 27) logits matrix."""
    tracer = StreamingBeamTracer(resources, temperature=temperature)
    steps = [tracer.step(logits_seq[i]) for i in range(len(logits_seq))]
    fin_dict = tracer.finalize_dict()
    fin_char = tracer.finalize_char()
    return {
        "raw_text": "".join(tracer.raw_chars),
        "dict_lm_text": fin_dict["best_text"],
        "char_3gram_text": fin_char["best_text"],
        "dict_lm_final": fin_dict,
        "char_3gram_final": fin_char,
        "steps": steps,
    }


def evaluate_tracer_on_monkeytype(
    logits_all: np.ndarray,
    mt_spec: dict[str, Any],
    resources: BeamResources,
    temperature: float = 1.4,
) -> dict[str, Any]:
    """Verify StreamingBeamTracer CER/WER across all m2_air_monkeytype prompts."""
    boundaries = mt_spec["prompt_boundaries"]
    refs = mt_spec["typed_text_per_prompt"]
    hyps_raw, hyps_char, hyps_dict = [], [], []
    for s, e in boundaries:
        res = decode_sequence_with_trace(logits_all[s:e], resources, temperature=temperature)
        hyps_raw.append(res["raw_text"])
        hyps_char.append(res["char_3gram_text"])
        hyps_dict.append(res["dict_lm_text"])
    return {
        "raw_argmax": compute_cer_wer(refs, hyps_raw),
        "char_3gram": compute_cer_wer(refs, hyps_char),
        "dict_lm": compute_cer_wer(refs, hyps_dict),
        "sample_refs": refs[:3],
        "sample_raw": hyps_raw[:3],
        "sample_char": hyps_char[:3],
        "sample_dict": hyps_dict[:3],
    }


class WordAcousticDecoder:
    """Fast vectorized single-word dictionary decoder with rebound & double-tap tolerance."""

    def __init__(
        self,
        resources: BeamResources,
        temperature: float = 1.4,
        lm_weight: float = 0.35,
    ) -> None:
        self.res = resources
        self.temperature = float(temperature)
        self.lm_weight = float(lm_weight)

        by_len: dict[int, list[str]] = {}
        for w in resources.dict_vocab:
            if w.isalpha() and 1 <= len(w) <= 14:
                by_len.setdefault(len(w), []).append(w)

        self._vocab_by_len: dict[int, tuple[list[str], np.ndarray, np.ndarray]] = {}
        for length, words in by_len.items():
            words_sorted = sorted(words)
            arr = np.array([[ord(c) - ord("a") for c in w] for w in words_sorted], dtype=np.int64)
            priors = np.array([resources.dict_vocab[w] for w in words_sorted], dtype=np.float64)
            self._vocab_by_len[length] = (words_sorted, arr, priors)

        self.cur_logits: list[np.ndarray] = []
        self.cur_raw_chars: list[str] = []
        self.cur_steps: list[dict[str, Any]] = []
        self.committed_words: list[dict[str, Any]] = []

    def reset(self, clear_committed: bool = True) -> None:
        self.cur_logits = []
        self.cur_raw_chars = []
        self.cur_steps = []
        if clear_committed:
            self.committed_words = []

    def _score_matrix(self, lp_26: np.ndarray, penalty: float = 0.0) -> dict[str, tuple[float, float]]:
        length = len(lp_26)
        if length not in self._vocab_by_len:
            return {}
        words, arr, priors = self._vocab_by_len[length]
        ac = lp_26[np.arange(length)[None, :], arr].sum(axis=1)
        tot = ac + self.lm_weight * priors + penalty
        k_take = min(6, len(words))
        top_idx = np.argpartition(tot, -k_take)[-k_take:]
        out: dict[str, tuple[float, float]] = {}
        for idx in top_idx:
            i = int(idx)
            w = words[i]
            val = (float(tot[i]), float(ac[i]))
            if w not in out or val[0] > out[w][0]:
                out[w] = val
        return out

    def decode_current(self) -> dict[str, Any]:
        if not self.cur_logits:
            return {
                "raw_word": "",
                "best_word": "",
                "top3_words": [],
                "n_clicks": 0,
            }
        mat = np.stack(self.cur_logits, axis=0)
        lp_27 = log_softmax_temp(mat, temperature=self.temperature)
        lp_26 = lp_27[:, :26]
        raw_word = "".join(self.cur_raw_chars)

        best_by_word: dict[str, tuple[float, float]] = {}
        for w, sc in self._score_matrix(lp_26, penalty=0.0).items():
            best_by_word[w] = sc

        length = len(lp_26)
        if length >= 3:
            # 1) Rebound drop tolerance: try omitting weakest single click if < 0.40 prob
            max_p = np.max(np.exp(lp_26), axis=1)
            drop_pos = int(np.argmin(max_p))
            if float(max_p[drop_pos]) < 0.40:
                lp_drop = np.delete(lp_26, drop_pos, axis=0)
                for w, sc in self._score_matrix(lp_drop, penalty=-1.8).items():
                    if w not in best_by_word or sc[0] > best_by_word[w][0]:
                        best_by_word[w] = sc

            # 2) Double-click collapse: e.g. 'tiime' -> 'time'
            for i in range(length - 1):
                if self.cur_raw_chars[i] == self.cur_raw_chars[i + 1]:
                    drop_i = i if float(max_p[i]) <= float(max_p[i + 1]) else i + 1
                    lp_dup = np.delete(lp_26, drop_i, axis=0)
                    for w, sc in self._score_matrix(lp_dup, penalty=-1.5).items():
                        if w not in best_by_word or sc[0] > best_by_word[w][0]:
                            best_by_word[w] = sc

        if not best_by_word:
            return {
                "raw_word": raw_word,
                "best_word": raw_word,
                "top3_words": [{"word": raw_word, "prob": 1.0, "score": 0.0}],
                "n_clicks": length,
            }

        ranked = sorted(best_by_word.items(), key=lambda kv: kv[1][0], reverse=True)
        top_cands = ranked[:3]
        scores = np.array([sc[0] for _, sc in top_cands], dtype=np.float64)
        exp_s = np.exp(scores - float(np.max(scores)))
        probs = exp_s / float(np.sum(exp_s))
        top3_words = [
            {"word": w, "prob": round(float(p), 4), "score": round(float(sc[0]), 3)}
            for (w, sc), p in zip(top_cands, probs)
        ]
        return {
            "raw_word": raw_word,
            "best_word": top3_words[0]["word"],
            "top3_words": top3_words,
            "n_clicks": length,
        }

    def push_keystroke(self, logits_27: np.ndarray, step_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        arr = np.asarray(logits_27, dtype=np.float64).ravel().copy()
        lp = log_softmax_temp(arr.reshape(1, -1), temperature=self.temperature)[0]
        probs = np.exp(lp)
        order = np.argsort(lp)[::-1]
        top3_acoustic = [
            {
                "idx": int(idx),
                "char": IDX_TO_CHAR[int(idx)],
                "label": LETTERS_26_SPACE[int(idx)],
                "prob": round(float(probs[int(idx)]), 4),
                "log_prob": round(float(lp[int(idx)]), 3),
            }
            for idx in order[:3]
        ]
        raw_ch = IDX_TO_CHAR[int(np.argmax(lp[:26]))]
        self.cur_logits.append(arr)
        self.cur_raw_chars.append(raw_ch)
        step_rec = {
            "t": len(self.cur_logits) - 1,
            "raw_char": raw_ch,
            "top3_acoustic": top3_acoustic,
            "probs_27": {LETTERS_26_SPACE[i]: round(float(probs[i]), 4) for i in range(len(LETTERS_26_SPACE))},
            **(step_meta or {}),
        }
        self.cur_steps.append(step_rec)
        decoded = self.decode_current()
        return {
            **step_rec,
            **decoded,
        }

    def _stats(self) -> dict[str, Any]:
        guided = [w for w in self.committed_words if w.get("target")]
        if not guided:
            return {"n_words": len(self.committed_words), "n_guided": 0, "n_correct": 0, "word_acc": None, "wer": None}
        n_ok = sum(1 for w in guided if w["exact_match"])
        acc = n_ok / len(guided)
        return {
            "n_words": len(self.committed_words),
            "n_guided": len(guided),
            "n_correct": n_ok,
            "word_acc": round(acc, 4),
            "wer": round(1.0 - acc, 4),
        }

    def commit_word(self, target_word: str = "") -> dict[str, Any]:
        decoded = self.decode_current()
        tgt = target_word.strip().lower()
        exact = bool(tgt and decoded["best_word"] == tgt) if tgt else None
        in_top3 = bool(tgt and any(c["word"] == tgt for c in decoded["top3_words"])) if tgt else None
        entry = {
            **decoded,
            "target": tgt,
            "exact_match": exact,
            "top3_match": in_top3,
        }
        if decoded["n_clicks"] > 0:
            self.committed_words.append(entry)
        self.reset(clear_committed=False)
        return {
            "committed": entry,
            "stats": self._stats(),
            "committed_words": self.committed_words[-24:],
        }

    def undo_last(self) -> dict[str, Any]:
        if self.cur_logits:
            self.cur_logits.pop()
            self.cur_raw_chars.pop()
            self.cur_steps.pop()
        elif self.committed_words:
            self.committed_words.pop()
        decoded = self.decode_current()
        return {
            **decoded,
            "cur_steps": list(self.cur_steps),
            "last_step": self.cur_steps[-1] if self.cur_steps else None,
            "stats": self._stats(),
            "committed_words": self.committed_words[-24:],
        }
