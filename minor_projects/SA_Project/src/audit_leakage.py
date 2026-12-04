"""Measure how well inter-transient background identifies its source recording."""
import argparse
import hashlib
import json
import platform
from pathlib import Path

import numpy as np
import scipy
import sklearn
import soundfile as sf
from scipy.fft import dct
from scipy.signal import butter, resample_poly, sosfiltfilt
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import LinearSVC
from threadpoolctl import threadpool_limits


RATE = 44100
SEED = 3025
FOLDS = 5
CAP = 10


def sources(raw):
    folders = {
        'jbfh_mbp_phone': raw / 'jbfh_dev/MBPWavs',
        'jbfh_mbp_zoom': raw / 'jbfh_dev/Zoom',
        'kad': raw / 'kad/mechanical_keyboard_dataset',
    }
    for name in ['hp', 'Lenovo', 'MSI', 'Mac', 'Messenger', 'Zoom']:
        folders['mka_' + name] = raw / 'mka_v3/extracted/MKA datasets' / name / 'Raw data'
    return folders


def quiet_starts(audio, sr):
    """Keep interior gaps only. Flag every active frame, including adjacent decays."""
    hop = round(sr * .005)
    end = len(audio) // hop * hop
    blocks = audio[:end].reshape(-1, hop)
    masks = []
    for samples in (blocks, np.diff(blocks, axis=1)):
        peaks = np.max(np.abs(samples), axis=1)
        floor = np.percentile(peaks, 25)
        mad = np.median(np.abs(peaks - np.median(peaks)))
        masks.append(peaks > max(floor * 2.5, floor + 4 * mad, 1e-7))
    active = np.flatnonzero(masks[0] | masks[1])
    guard = int(np.ceil(sr * .15))
    width = round(sr * .1)
    starts = []
    for before, after in zip(active[:-1], active[1:]):
        left = (before + 1) * hop + guard
        right = after * hop - guard
        starts.extend(range(left, right - width + 1, width))
    return starts


def mel_filters():
    fft_hz = np.fft.rfftfreq(512, 1 / RATE)
    mel_max = 2595 * np.log10(1 + RATE / 1400)
    edges = 700 * np.expm1(np.linspace(0, mel_max, 28) * np.log(10) / 2595)
    filters = []
    for lo, mid, hi in zip(edges, edges[1:], edges[2:]):
        filters.append(np.maximum(0, np.minimum((fft_hz - lo) / (mid - lo),
                                                (hi - fft_hz) / (hi - mid))))
    return np.array(filters)


def features(x, filters):
    # Average periodogram across Hann frames. Compute cepstra per frame before averaging.
    frames = np.lib.stride_tricks.sliding_window_view(x, 512)[::256]
    hann = np.hanning(512)
    power = abs(np.fft.rfft(frames * hann, axis=1)) ** 2 / (RATE * sum(hann ** 2))
    power[:, 1:-1] *= 2
    log_psd = np.log(np.maximum(power.mean(axis=0), 1e-18))
    mel = np.log(np.maximum(power @ filters.T, 1e-18))
    mfcc = dct(mel, type=2, norm='ortho', axis=1)[:, :13].mean(axis=0)
    return np.r_[log_psd, mfcc]


def evaluate(conditions, labels):
    scores = {'svm': {}, 'logistic': {}}
    cv = list(StratifiedKFold(FOLDS, shuffle=True, random_state=SEED).split(labels, labels))
    for name, values in conditions.items():
        for model, cls in [('svm', LinearSVC(dual='auto', max_iter=10000, random_state=SEED)),
                           ('logistic', LogisticRegression(max_iter=2000))]:
            hits, sizes, params, iterations = [], [], [], []
            for train, test in cv:
                pipe = make_pipeline(StandardScaler(), cls)
                pipe.fit(values[train], labels[train])
                hits.append(int(np.sum(pipe.predict(values[test]) == labels[test])))
                sizes.append(len(test))
                params.append(int(cls.coef_.size + cls.intercept_.size))
                iterations.append(int(np.max(cls.n_iter_)))
                if iterations[-1] >= cls.max_iter:
                    raise RuntimeError(f'{model} reached its iteration limit')
            scores[model][name] = dict(correct=hits, totals=sizes,
                                      accuracy=sum(hits) / sum(sizes),
                                      classifier_parameters=params, iterations=iterations)
    for model in scores.values():
        model['drop_percentage_points'] = 100 * (model['raw']['accuracy'] -
                                                  model['mitigated']['accuracy'])
    return scores


def audit_folder(folder):
    paths = sorted(p for p in folder.iterdir() if p.suffix.lower() == '.wav')
    if not paths:
        raise ValueError(f'No WAV files in {folder}')
    filters = mel_filters()
    highpass = butter(4, 150, 'highpass', fs=RATE, output='sos')
    raw, filtered, labels, exclusions = [], [], [], []
    zero = 0
    selection = hashlib.sha256()
    candidates = 0
    for index, path in enumerate(paths):
        channels, sr = sf.read(path, always_2d=True)
        audio = channels.mean(axis=1)
        starts = quiet_starts(audio, sr)
        candidates += len(starts)
        if len(starts) < FOLDS:
            exclusions.append(dict(file=path.name, candidates=len(starts)))
            continue
        n = min(len(starts), CAP)
        for i in np.linspace(0, len(starts) - 1, n, dtype=int):
            pos = starts[i]
            selection.update(f'{path.name}\t{pos}\n'.encode())
            gap = audio[pos:pos + round(.1 * sr)]
            divisor = np.gcd(RATE, sr)
            x = resample_poly(gap, RATE // divisor, sr // divisor)
            if len(x) != 4410 or not np.isfinite(x).all():
                raise ValueError(f'Invalid silence interval in {path}')
            zero += int(not np.any(x))
            raw.append(features(x, filters))
            hp = sosfiltfilt(highpass, x)
            hp /= max(np.sqrt(np.mean(hp ** 2)), 1e-12)
            filtered.append(features(hp, filters))
            labels.append(index)
    counts = np.unique(labels, return_counts=True)[1]
    result = dict(recordings=len(paths), classes=len(counts), candidates=candidates, gaps=len(labels),
                  all_zero_gaps=zero, excluded_insufficient_gaps=exclusions,
                  selection_sha256=selection.hexdigest())
    if len(counts) >= 2:
        result.update(uniform_chance=1 / len(counts), majority_fraction=max(counts).item() / len(labels),
                      scores=evaluate(dict(raw=np.array(raw), mitigated=np.array(filtered)), np.array(labels)))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    result = dict(seed=SEED, folds=FOLDS, max_gaps_per_recording=CAP, gap_ms=100,
                  minimum_guard_ms=150, frame_ms=5, highpass_hz=150, rms_floor=1e-12,
                  feature_rate=RATE, fft_size=512, frame_step=256, mel_bands=26, cepstra=13,
                  stratification='source recording, shuffled disjoint gaps, shared recordings across folds',
                  noise_jitter=False, both_models_C=1.0, features=270, numeric_threads=1,
                  signal_baseline='unrun', skaid_key_control='unrun',
                  versions=dict(python=platform.python_version(), numpy=np.__version__,
                                scipy=scipy.__version__, sklearn=sklearn.__version__, soundfile=sf.__version__),
                  datasets={})
    with threadpool_limits(limits=1):
        for name, folder in sources(args.raw).items():
            result['datasets'][name] = audit_folder(folder)
            print(name, result['datasets'][name]['gaps'], flush=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, allow_nan=False) + '\n')


if __name__ == '__main__':
    main()
