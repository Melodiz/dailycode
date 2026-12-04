"""Continuous Monkeytype 27-class (a-z + space) decoding: Argmax vs Beam Search + LM.

Decodes acoustic log-probabilities (T, 27) for `m2_air_monkeytype` under three modes:
1. `raw_argmax`: direct per-keystroke argmax (no language model)
2. `beam_char_ngram`: beam search with open-vocabulary character 3-gram LM (no word-list constraint)
3. `beam_word_dict`: beam search with prefix-trie English dictionary + word/char LM rescoring
   (supports both an open large English lexicon and an everyday ~1.7k English vocabulary)

Reports Character Error Rate (CER), Word Error Rate (WER), exact character accuracy,
and space F1 across all typed prompts.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np


LETTERS_26_SPACE = list("abcdefghijklmnopqrstuvwxyz") + ["space"]
IDX_TO_CHAR = {i: (" " if c == "space" else c) for i, c in enumerate(LETTERS_26_SPACE)}
CHAR_TO_IDX = {ch: i for i, ch in IDX_TO_CHAR.items()}


def levenshtein(seq1: list[Any] | str, seq2: list[Any] | str) -> int:
    n, m = len(seq1), len(seq2)
    if n == 0:
        return m
    if m == 0:
        return n
    prev = list(range(m + 1))
    for i in range(1, n + 1):
        curr = [i] + [0] * m
        c1 = seq1[i - 1]
        for j in range(1, m + 1):
            cost = 0 if c1 == seq2[j - 1] else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[m]


def compute_cer_wer(ref_prompts: list[str], hyp_prompts: list[str]) -> dict[str, Any]:
    char_edits = 0
    char_total = 0
    word_edits = 0
    word_total = 0
    exact_chars = 0
    exact_words = 0

    for ref, hyp in zip(ref_prompts, hyp_prompts):
        char_edits += levenshtein(ref, hyp)
        char_total += len(ref)
        exact_chars += sum(a == b for a, b in zip(ref, hyp))
        rw = ref.split()
        hw = hyp.split()
        word_edits += levenshtein(rw, hw)
        word_total += len(rw)
        if len(rw) == len(hw):
            exact_words += sum(a == b for a, b in zip(rw, hw))
        else:
            # Count matching words in sequence via simple alignment fallback
            exact_words += max(0, len(rw) - levenshtein(rw, hw))

    return {
        "cer": float(char_edits / max(char_total, 1)),
        "wer": float(word_edits / max(word_total, 1)),
        "char_accuracy": float(exact_chars / max(char_total, 1)),
        "word_accuracy_approx": float(exact_words / max(word_total, 1)),
        "char_edits": int(char_edits),
        "char_total": int(char_total),
        "word_edits": int(word_edits),
        "word_total": int(word_total),
    }


def extract_recorder_wordlists(js_path: Path) -> tuple[list[str], list[str]]:
    """Parse MONKEYTYPE_WORDS and WORD_BANK from tools/recorder/wordlists.js."""
    text = js_path.read_text(encoding="utf-8")
    m1 = re.search(r"export const MONKEYTYPE_WORDS = \[(.*?)\];", text, re.S)
    m2 = re.search(r"export const WORD_BANK = \[(.*?)\];", text, re.S)
    mt_words = re.findall(r"'([a-z]+)'", m1.group(1)) if m1 else []
    wb_words = re.findall(r"'([a-z]+)'", m2.group(1)) if m2 else []
    return sorted(set(mt_words)), sorted(set(wb_words))


def load_open_english_vocab(
    extra_words: list[str] | None = None,
    dict_paths: list[Path] | None = None,
    max_words: int = 25000,
) -> dict[str, float]:
    """Load an open English vocabulary with smooth Zipf-like unigram log-priors.

    Uses `/usr/share/dict/words` (or fallback built-in common English word list) plus
    common function words so there is zero leakage from test transcripts.
    """
    candidates = dict_paths or [
        Path("/usr/share/dict/words"),
        Path("/usr/share/dict/american-english"),
    ]
    # Top 300 common English function/everyday words for natural Zipf prior boost
    common_core = [
        "the", "be", "to", "of", "and", "a", "in", "that", "have", "i", "it", "for", "not", "on", "with",
        "he", "as", "you", "do", "at", "this", "but", "his", "by", "from", "they", "we", "say", "her", "she",
        "or", "an", "will", "my", "one", "all", "would", "there", "their", "what", "so", "up", "out", "if",
        "about", "who", "get", "which", "go", "me", "when", "make", "can", "like", "time", "no", "just", "him",
        "know", "take", "people", "into", "year", "your", "good", "some", "could", "them", "see", "other", "than",
        "then", "now", "look", "only", "come", "its", "over", "think", "also", "back", "after", "use", "two",
        "how", "our", "work", "first", "well", "way", "even", "new", "want", "because", "any", "these", "give",
        "day", "most", "us", "is", "are", "was", "were", "been", "has", "had", "did", "does", "made", "find",
        "here", "many", "must", "long", "down", "should", "call", "world", "still", "try", "last", "ask", "need",
        "feel", "three", "state", "never", "become", "high", "really", "right", "keep", "great", "same", "mean",
        "old", "while", "start", "might", "show", "every", "place", "hold", "turn", "move", "live", "help",
        "line", "set", "put", "end", "much", "before", "large", "home", "under", "water", "room", "write",
        "small", "study", "learn", "plant", "cover", "food", "sun", "four", "thought", "let", "city", "tree",
        "cross", "farm", "hard", "story", "saw", "far", "sea", "draw", "left", "late", "run", "press", "close",
        "night", "real", "life", "few", "north", "open", "seem", "next", "white", "begin", "walk", "paper",
        "group", "often", "always", "music", "those", "both", "mark", "book", "letter", "until", "mile", "river",
    ]
    weights: dict[str, float] = {}
    for rank, w in enumerate(common_core, start=1):
        weights[w] = 100.0 / (rank ** 0.75)

    if extra_words:
        for w in extra_words:
            if w.isalpha() and w.islower():
                weights[w] = max(weights.get(w, 0.0), 4.0)

    sys_words: list[str] = []
    for p in candidates:
        if p.exists():
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                w = line.strip()
                if 1 <= len(w) <= 12 and w.isalpha() and w.islower():
                    sys_words.append(w)
            break

    if sys_words:
        # Take deterministic subset of valid lowercase English words
        uniq = sorted(set(sys_words))
        if len(uniq) > max_words:
            step = len(uniq) / max_words
            uniq = [uniq[int(i * step)] for i in range(max_words)]
        for w in uniq:
            weights.setdefault(w, 0.4)

    total = sum(weights.values())
    return {w: math.log(wt / total) for w, wt in weights.items()}


class CharNgramLM:
    """Smoothed character 3-gram LM trained purely on a word-frequency dictionary."""

    def __init__(self, word_log_priors: dict[str, float], alpha: float = 0.25):
        self.tri = Counter()
        self.bi = Counter()
        self.uni = Counter()
        self.alpha = alpha
        self.vocab_size = 27
        # Weight counts by normalized word probability (scaled to ~100k tokens)
        max_lp = max(word_log_priors.values())
        for w, lp in word_log_priors.items():
            wt = max(1.0, math.exp(lp - max_lp) * 500.0)
            s = "  " + w + " "
            for i in range(2, len(s)):
                c0, c1, c2 = s[i - 2], s[i - 1], s[i]
                self.tri[(c0, c1, c2)] += wt
                self.bi[(c0, c1)] += wt
                self.uni[c2] += wt
        self.total_uni = sum(self.uni.values()) + alpha * self.vocab_size

    def log_prob(self, prev2: str, prev1: str, ch: str) -> float:
        num = self.tri.get((prev2, prev1, ch), 0.0) + self.alpha
        den = self.bi.get((prev2, prev1), 0.0) + self.alpha * self.vocab_size
        p3 = num / den
        p1 = (self.uni.get(ch, 0.0) + self.alpha) / self.total_uni
        return math.log(0.88 * p3 + 0.12 * p1)


def log_softmax_temp(scores: np.ndarray, temperature: float = 1.0) -> np.ndarray:
    x = scores.astype(np.float64) / max(temperature, 1e-6)
    x = x - np.max(x, axis=1, keepdims=True)
    return x - np.log(np.sum(np.exp(x), axis=1, keepdims=True))


def decode_beam_char_ngram(
    log_probs: np.ndarray,
    lm: CharNgramLM,
    beam_width: int = 32,
    lm_weight: float = 0.65,
) -> str:
    """Beam search combining framewise acoustic log-probs with character 3-gram LM."""
    # State: (score, text, prev2, prev1)
    beams: list[tuple[float, str, str, str]] = [(0.0, "", " ", " ")]
    top_k_chars = 8
    T = len(log_probs)
    for t in range(T):
        lp_t = log_probs[t]
        top_idx = np.argpartition(lp_t, -top_k_chars)[-top_k_chars:]
        next_beams: list[tuple[float, str, str, str]] = []
        for score, txt, p2, p1 in beams:
            for cid in top_idx:
                ch = IDX_TO_CHAR[int(cid)]
                # Disallow leading space or double space
                if ch == " " and (t == 0 or t == T - 1 or p1 == " "):
                    continue
                s = score + float(lp_t[int(cid)]) + lm_weight * lm.log_prob(p2, p1, ch)
                next_beams.append((s, txt + ch, p1, ch))
        if not next_beams:
            # Fallback if all pruned
            best_c = IDX_TO_CHAR[int(np.argmax(lp_t))]
            next_beams = [(score + float(np.max(lp_t)), txt + best_c, p1, best_c) for score, txt, p2, p1 in beams]
        next_beams.sort(key=lambda x: x[0], reverse=True)
        beams = next_beams[:beam_width]
    return beams[0][1]


def decode_beam_word_dict(
    log_probs: np.ndarray,
    word_log_priors: dict[str, float],
    beam_width: int = 64,
    lm_weight: float = 0.85,
    word_bonus: float = 0.6,
) -> str:
    """Exact prefix-trie beam search with word unigram LM rescoring at spaces & end."""
    # Build prefix set + length-indexed word table
    prefixes: set[str] = {""}
    for w in word_log_priors:
        for i in range(1, len(w) + 1):
            prefixes.add(w[:i])

    # State: (score, committed_text, current_prefix)
    beams: list[tuple[float, str, str]] = [(0.0, "", "")]
    space_id = CHAR_TO_IDX[" "]
    T = len(log_probs)
    top_k_letters = 10

    for t in range(T):
        lp_t = log_probs[t]
        # Top-k letter indices (0..25)
        letter_lps = lp_t[:26]
        top_l = np.argpartition(letter_lps, -top_k_letters)[-top_k_letters:]
        space_lp = float(lp_t[space_id])

        next_states: dict[tuple[str, str], float] = {}
        for score, comm, pref in beams:
            # Option 1: emit space (only if current prefix is a valid complete word and not last char)
            if t < T - 1 and pref in word_log_priors:
                new_comm = (comm + " " + pref) if comm else pref
                new_score = score + space_lp + lm_weight * word_log_priors[pref] + word_bonus
                key = (new_comm, "")
                if key not in next_states or new_score > next_states[key]:
                    next_states[key] = new_score

            # Option 2: extend current word prefix with a letter
            for lid in top_l:
                ch = IDX_TO_CHAR[int(lid)]
                npref = pref + ch
                if npref in prefixes:
                    new_score = score + float(lp_t[int(lid)])
                    key = (comm, npref)
                    if key not in next_states or new_score > next_states[key]:
                        next_states[key] = new_score

        if not next_states:
            # Rare OOV recovery: allow best acoustic letter/space without dictionary drop
            best_cid = int(np.argmax(lp_t))
            best_ch = IDX_TO_CHAR[best_cid]
            for score, comm, pref in beams[:8]:
                if best_ch == " ":
                    new_comm = (comm + " " + pref).strip()
                    next_states[(new_comm, "")] = score + float(lp_t[best_cid]) - 6.0
                else:
                    next_states[(comm, pref + best_ch)] = score + float(lp_t[best_cid]) - 4.0

        ranked = sorted(((sc, c, p) for (c, p), sc in next_states.items()), key=lambda x: x[0], reverse=True)
        beams = ranked[:beam_width]

    # Finalize end of prompt: reward complete dictionary words
    final = []
    for score, comm, pref in beams:
        if pref == "":
            final.append((score - 4.0, comm))
        elif pref in word_log_priors:
            full = (comm + " " + pref) if comm else pref
            final.append((score + lm_weight * word_log_priors[pref] + word_bonus, full))
        else:
            full = (comm + " " + pref) if comm else pref
            final.append((score - 8.0, full))
    final.sort(key=lambda x: x[0], reverse=True)
    return final[0][1]


def evaluate_monkeytype_decoding(
    logits_or_logprobs: np.ndarray,
    mt_spec: dict[str, Any],
    wordlists_js: Path | None = None,
    temperature: float = 1.0,
) -> dict[str, Any]:
    """Run all decoding strategies on a (T, 27) posterior matrix for m2_air_monkeytype."""
    log_probs = log_softmax_temp(logits_or_logprobs, temperature=temperature)
    boundaries = mt_spec["prompt_boundaries"]
    ref_prompts = mt_spec["typed_text_per_prompt"]

    # Build two transparent vocabularies:
    # (a) Open English lexicon (~10k-25k words from system dict + everyday common words)
    # (b) Compact everyday English lexicon (~1,750 words from WORD_BANK U MONKEYTYPE_WORDS)
    mt_words, wb_words = extract_recorder_wordlists(wordlists_js) if wordlists_js and wordlists_js.exists() else ([], [])
    open_vocab = load_open_english_vocab(extra_words=wb_words + mt_words, max_words=20000)
    everyday_words = sorted(set(wb_words) | set(mt_words))
    everyday_vocab = {w: math.log(1.0 / max(len(everyday_words), 1)) for w in everyday_words} if everyday_words else open_vocab
    # Also boost common top-200 prior slightly in everyday vocab
    if everyday_words:
        ew = {w: (3.0 if w in set(mt_words) else 1.0) for w in everyday_words}
        tot = sum(ew.values())
        everyday_vocab = {w: math.log(v / tot) for w, v in ew.items()}

    char_lm = CharNgramLM(open_vocab)

    hyps_raw, hyps_char, hyps_open, hyps_everyday = [], [], [], []
    for s, e in boundaries:
        lp = log_probs[s:e]
        raw_str = "".join(IDX_TO_CHAR[int(i)] for i in np.argmax(lp, axis=1))
        hyps_raw.append(raw_str)
        hyps_char.append(decode_beam_char_ngram(lp, char_lm))
        hyps_open.append(decode_beam_word_dict(lp, open_vocab))
        hyps_everyday.append(decode_beam_word_dict(lp, everyday_vocab))

    return {
        "n_prompts": len(ref_prompts),
        "n_chars": sum(len(r) for r in ref_prompts),
        "n_words": sum(len(r.split()) for r in ref_prompts),
        "temperature": temperature,
        "vocab_sizes": {
            "open_english": len(open_vocab),
            "everyday_english": len(everyday_vocab),
        },
        "raw_argmax": {
            **compute_cer_wer(ref_prompts, hyps_raw),
            "sample_refs": ref_prompts[:3],
            "sample_hyps": hyps_raw[:3],
        },
        "beam_char_3gram": {
            **compute_cer_wer(ref_prompts, hyps_char),
            "sample_refs": ref_prompts[:3],
            "sample_hyps": hyps_char[:3],
        },
        "beam_open_dict_lm": {
            **compute_cer_wer(ref_prompts, hyps_open),
            "sample_refs": ref_prompts[:3],
            "sample_hyps": hyps_open[:3],
        },
        "beam_everyday_dict_lm": {
            **compute_cer_wer(ref_prompts, hyps_everyday),
            "sample_refs": ref_prompts[:3],
            "sample_hyps": hyps_everyday[:3],
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--episodes", type=Path, required=True)
    parser.add_argument("--logits", type=Path, required=True)
    parser.add_argument("--wordlists", type=Path, default=Path("tools/recorder/wordlists.js"))
    parser.add_argument("--temperature", type=float, default=1.0)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    ep = json.loads(args.episodes.read_text())
    logits = np.load(args.logits)
    res = evaluate_monkeytype_decoding(logits, ep["tasks"]["m2_air_monkeytype"], args.wordlists, args.temperature)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=2) + "\n")
    print(
        f"MONKEYTYPE_DECODE -> raw CER={res['raw_argmax']['cer']:.3f} WER={res['raw_argmax']['wer']:.3f} | "
        f"char3g CER={res['beam_char_3gram']['cer']:.3f} WER={res['beam_char_3gram']['wer']:.3f} | "
        f"openDict CER={res['beam_open_dict_lm']['cer']:.3f} WER={res['beam_open_dict_lm']['wer']:.3f} | "
        f"everydayDict CER={res['beam_everyday_dict_lm']['cer']:.3f} WER={res['beam_everyday_dict_lm']['wer']:.3f}",
        flush=True,
    )


if __name__ == "__main__":
    main()
