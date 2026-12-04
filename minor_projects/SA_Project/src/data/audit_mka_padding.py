"""Compare file-level signal levels in the two MKA source folders on the VPS."""

import argparse
import json
from collections import defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import soundfile as sf


PLATFORMS = ("hp", "Lenovo", "MSI", "Mac", "Messenger", "Zoom")
FOLDERS = ("Raw data", "Sound Segment(wav)")


def edge_time(quiet, lengths, sample_rate):
    active = np.flatnonzero(~quiet)
    if not active.size:
        return lengths.sum() * 1000 / sample_rate
    edge_samples = lengths[: active[0]].sum() + lengths[active[-1] + 1 :].sum()
    return edge_samples * 1000 / sample_rate


def measure(pcm, rate):
    # Keep stereo power even when the two channels have opposite polarity.
    if not len(pcm) or rate % 100:
        raise ValueError("Expected nonempty PCM and an integral 10 ms frame size")
    starts = np.arange(0, len(pcm), rate // 100)
    lengths = np.diff(np.append(starts, len(pcm)))
    power = np.square(pcm.astype(np.float64) / 32768).mean(axis=1)
    frame_power = np.add.reduceat(power, starts) / lengths
    levels = 10 * np.log10(np.maximum(frame_power, 1e-12))
    floor = np.percentile(levels, 20)
    peak = levels.max()
    relative = min(floor + 6, peak - 12)
    relative_ms = edge_time(levels <= relative, lengths, rate)
    absolute_ms = edge_time(levels <= -50, lengths, rate)
    duration_ms = len(pcm) * 1000 / rate
    rail = (pcm == -32768) | (pcm == 32767)
    return dict(
        relative_edge_ms=relative_ms,
        absolute_edge_ms=absolute_ms,
        relative_edge_fraction=relative_ms / duration_ms,
        absolute_edge_fraction=absolute_ms / duration_ms,
        contrast_db=peak - floor,
        peak_frame_dbfs=peak,
        floor_frame_dbfs=floor,
        rail_channel_samples=int(rail.sum()),
        channel_samples=pcm.size,
    )


def summarize(rows):
    if not rows:
        raise ValueError("MKA source directory contains no WAVs")
    result = dict(
        files=len(rows),
        files_with_rails=sum(r["rail_channel_samples"] > 0 for r in rows),
        rail_channel_samples=sum(r["rail_channel_samples"] for r in rows),
        channel_samples=sum(r["channel_samples"] for r in rows),
    )
    contrast = np.array([r["contrast_db"] for r in rows])
    for cutoff in (6, 12, 18):
        result[f"files_contrast_below_{cutoff}db"] = int(np.sum(contrast < cutoff))
    for metric in (
        "relative_edge_ms",
        "absolute_edge_ms",
        "relative_edge_fraction",
        "absolute_edge_fraction",
        "contrast_db",
        "peak_frame_dbfs",
        "floor_frame_dbfs",
    ):
        values = [r[metric] for r in rows]
        result[metric] = {
            f"p{q}": round(float(np.percentile(values, q)), 6) for q in (10, 50, 90)
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path("datasets/raw/mka_v3/extracted/MKA datasets")
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("datasets/processed/pretrain_v1/mka_padding.json"),
    )
    args = parser.parse_args()
    pooled = defaultdict(list)
    groups = {}
    for platform in PLATFORMS:
        groups[platform] = {}
        for folder in FOLDERS:
            files = sorted(
                p
                for p in (args.root / platform / folder).rglob("*")
                if p.is_file() and p.suffix.lower() == ".wav"
            )
            rows = []
            for path in files:
                with sf.SoundFile(path) as f:
                    if f.subtype != "PCM_16":
                        raise ValueError(f"Unexpected PCM subtype in {path}")
                    rows.append(
                        measure(f.read(dtype="int16", always_2d=True), f.samplerate)
                    )
            groups[platform][folder] = summarize(rows)
            pooled[folder].extend(rows)
    result = dict(
        scope="All WAV occurrences in the two designated folders per platform. Each file carries equal weight, including repeated content. Aggregate and matrix folders excluded.",
        frames="Non-overlapping 10 ms frames from sample zero. Keep the final partial frame. Average squared PCM/32768 across time and channels. Convert to power dBFS with a -120 dBFS floor.",
        contrast="Maximum frame dBFS minus the within-file 20th percentile frame dBFS. Low contrast is strictly below 12 dB. Counts at 6 and 18 dB show threshold sensitivity. The background proxy can include overlapping sound.",
        edge_definition="Total duration of consecutive quiet frames touching the start or end. A fully quiet file contributes its full duration once. Relative quiet requires a level within 6 dB above the file floor and at least 12 dB below the peak. Absolute quiet uses <= -50 dBFS.",
        clipping="Samples at either signed PCM16 rail, counted per channel. A rail hit alone does not establish analogue overload.",
        pooled={folder: summarize(rows) for folder, rows in pooled.items()},
        platforms=groups,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=args.output.parent, delete=False) as f:
        json.dump(result, f, sort_keys=True, indent=2, allow_nan=False)
        f.write("\n")
    Path(f.name).replace(args.output)


if __name__ == "__main__":
    main()
