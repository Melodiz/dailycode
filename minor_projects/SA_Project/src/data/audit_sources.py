"""Audit staged source recordings on the VPS. Writes source metadata only.

Run from ~/SA_Project with .venv/bin/python src/data/audit_sources.py
"""

import csv
import hashlib
import json
import platform
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path

import imageio_ffmpeg
import numpy as np
import soundfile as sf


ROOT = Path("datasets/raw")
OUT = Path("datasets/processed/pretrain_v1")
SOURCES = {"jbfh_dev", "kad", "mka_v3", "pinto_v8", "skaid"}
PLATFORMS = {"hp", "Lenovo", "MSI", "Mac", "Messenger", "Zoom"}
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def source_group(path):
    parts = path.relative_to(ROOT).parts
    source = parts[0]
    if source == "mka_v3":
        return "/".join(parts[3:5])
    if source == "kad":
        return "/".join(parts[1:-1])
    if source == "jbfh_dev":
        return parts[1]
    if source == "pinto_v8":
        return parts[-2]
    return "recordings"


def audio_format(path):
    if path.relative_to(ROOT).parts[0] == "skaid":
        cmd = [
            FFMPEG,
            "-nostdin",
            "-hide_banner",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-frames:a",
            "0",
            "-f",
            "null",
            "-",
        ]
        log = subprocess.run(cmd, capture_output=True, check=True).stderr.decode()
        stream = next(
            s for s in log.splitlines() if "Stream #0:" in s and "Audio:" in s
        )
        match = re.search(r"Audio: (\w+).*?, (\d+) Hz, (mono|stereo),", stream)
        if not match:
            raise ValueError(f"Unrecognized channel layout or codec in {path}")
        codec, rate, layout = match.groups()
        return (
            path.suffix.lower()[1:],
            codec,
            int(rate),
            {"mono": 1, "stereo": 2}[layout],
        )
    info = sf.info(path)
    return (info.format, info.subtype, info.samplerate, info.channels)


def decoded_blocks(path, channels):
    if path.relative_to(ROOT).parts[0] == "skaid":
        cmd = [
            FFMPEG,
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-f",
            "f32le",
            "-c:a",
            "pcm_f32le",
            "-",
        ]
        with (
            tempfile.TemporaryFile() as errors,
            subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors) as proc,
        ):
            for chunk in iter(lambda: proc.stdout.read(65536 * channels * 4), b""):
                yield np.frombuffer(chunk, dtype="<f4").reshape(-1, channels)
            if proc.wait():
                errors.seek(0)
                raise ValueError(errors.read(400).decode(errors="replace"))
    else:
        with sf.SoundFile(path) as reader:
            yield from reader.blocks(blocksize=65536, dtype="float32", always_2d=True)


def inspect(args):
    path, fmt = args
    container, codec, rate, channels = fmt
    digest = hashlib.md5()
    count = zero_frames = 0
    first = last = None
    for block in decoded_blocks(path, channels):
        if not np.isfinite(block).all():
            raise ValueError(f"Nonfinite audio in {path}")
        quantized = np.rint(block * 32768).clip(-32768, 32767).astype("<i2")
        digest.update(quantized.tobytes())
        active = np.flatnonzero(np.any(quantized != 0, axis=1))
        zero_frames += len(block) - active.size
        if active.size:
            if first is None:
                first = count + int(active[0])
            last = count + int(active[-1])
        count += len(block)
    if not count:
        raise ValueError(f"Empty decoded stream in {path}")
    if path.suffix.lower() == ".wav" and count != sf.info(path).frames:
        raise ValueError(f"Decoded WAV length disagrees with header for {path}")
    rel = path.relative_to(ROOT)
    with path.open("rb") as raw:
        sha256 = hashlib.file_digest(raw, "sha256").hexdigest()
    return dict(
        file=str(rel),
        dataset=rel.parts[0],
        group=source_group(path),
        container=container,
        codec=codec,
        sample_rate=rate,
        channels=channels,
        frames=count,
        pcm16_md5=digest.hexdigest(),
        file_sha256=sha256,
        leading_zero_frames=count if first is None else first,
        trailing_zero_frames=count if last is None else count - last - 1,
        zero_frames=int(zero_frames),
        all_zero_pcm16=first is None,
    )


def content_key(row):
    return row["sample_rate"], row["channels"], row["frames"], row["pcm16_md5"]


def compare(reference, other, key=content_key):
    """Consume equal-content occurrences one-to-one, including renamed recordings."""
    index = defaultdict(list)
    for row in reference:
        index[key(row)].append(row["file"])
    pairs = {}
    unmatched = []
    for row in other:
        names = index[key(row)]
        if names:
            pairs[row["file"]] = names.pop()
        else:
            unmatched.append(row["file"])
    unused = sorted(name for names in index.values() for name in names)
    return pairs, unmatched, unused


def distribution(rows):
    duration = [r["frames"] / r["sample_rate"] for r in rows]
    edge = [
        1000 * (r["leading_zero_frames"] + r["trailing_zero_frames"]) / r["sample_rate"]
        for r in rows
    ]
    zero_fraction = [r["zero_frames"] / r["frames"] for r in rows]
    result = {"files": len(rows)}
    for name, values in [
        ("duration_s", duration),
        ("edge_zero_ms", edge),
        ("all_channels_zero_fraction", zero_fraction),
    ]:
        for quantile in (10, 50, 90):
            result[f"{name}_p{quantile}"] = round(
                float(np.percentile(values, quantile)), 8
            )
    return result


def disposition(rows):
    kad = [r for r in rows if r["dataset"] == "kad"]
    orig = [r for r in kad if r["group"] == "mechanical_keyboard_dataset"]
    copy = [r for r in kad if r["group"] == "new_test/mechanical_keyboard_dataset"]
    kd, ke, km = compare(orig, copy)
    kbytes = compare(orig, copy, lambda r: r["file_sha256"])[0]
    mka = [r for r in rows if r["dataset"] == "mka_v3"]
    results = {}
    duplicates = dict(kd)
    for name, agggroup in [
        ("Raw data", "Raw Data"),
        ("Sound Segment(wav)", "Sound Segment(wav)"),
    ]:
        ref = [r for r in mka if r["group"] in {p + "/" + name for p in PLATFORMS}]
        agg = [r for r in mka if r["group"] == "All Dataset/" + agggroup]
        pairs, extra, missing = compare(ref, agg)
        bytepairs = compare(ref, agg, lambda r: r["file_sha256"])[0]
        representatives = {}
        for r in ref:
            canonical = representatives.setdefault(content_key(r), r["file"])
            if canonical != r["file"]:
                duplicates[r["file"]] = canonical
        for r in agg:
            if content_key(r) in representatives:
                duplicates[r["file"]] = representatives[content_key(r)]
        aggregate_content = {content_key(r) for r in agg}
        results[name] = dict(
            platform=distribution(ref),
            aggregate_files=len(agg),
            pcm_pairs=len(pairs),
            byte_pairs=len(bytepairs),
            aggregate_unmatched=extra,
            platform_unmatched=missing,
            aggregate_without_platform_content=[
                r["file"] for r in agg if content_key(r) not in representatives
            ],
            platform_without_aggregate_content=[
                r["file"] for r in ref if content_key(r) not in aggregate_content
            ],
            unique_platform_pcm=len({content_key(r) for r in ref}),
        )
    for r in rows:
        name, group = r["file"], r["group"]
        status, reason = "decoded_source", "Verified full source stream"
        if name in duplicates:
            status, reason = "excluded_duplicate", duplicates[name]
        elif r["dataset"] == "mka_v3" and group.startswith("All Dataset/"):
            status, reason = "excluded", "Aggregate folder outside designated platforms"
        elif r["dataset"] == "mka_v3" and group.split("/")[-1] not in {
            "Raw data",
            "Sound Segment(wav)",
        }:
            status, reason = "excluded", "WAV outside designated source directories"
        elif r["dataset"] == "kad" and group != "mechanical_keyboard_dataset":
            status, reason = "excluded", "Outside original mechanical recordings"
        r.update(source_status=status, source_status_reason=reason)
    return {
        "kad": {
            "original": len(orig),
            "duplicate_folder": len(copy),
            "pcm_pairs": len(kd),
            "byte_pairs": len(kbytes),
            "unmatched_copy": ke,
            "unmatched_original": km,
        },
        "mka": results,
    }


def skaid_sessions(files):
    folder = ROOT / "skaid"
    with (folder / "archives/all_participants_demographics.csv").open(
        encoding="utf-8-sig"
    ) as f:
        people = [
            r["Session ID"].strip().replace("qt_session_", "qt_")
            for r in csv.DictReader(f)
        ]
    logs = Counter(
        p.stem.removesuffix("_full_text") for p in (folder / "extracted").rglob("*.csv")
    )
    audio = Counter(
        p.parent.name for p in files if p.relative_to(ROOT).parts[0] == "skaid"
    )
    return dict(
        demographic_rows=len(people),
        demographic_unique=len(set(people)),
        csv_sessions=len(logs),
        csv_files=sum(logs.values()),
        audio_sessions=len(audio),
        audio_files=sum(audio.values()),
        missing_audio_for_demographics=sorted(set(people) - audio.keys()),
        missing_audio_for_csv=sorted(logs.keys() - audio.keys()),
        missing_demographics_for_audio=sorted(audio.keys() - set(people)),
        missing_csv_for_audio=sorted(audio.keys() - logs.keys()),
        atypical_audio_counts={k: v for k, v in audio.items() if v != 2},
    )


def source_tables(rows):
    pinto_dir = ROOT / "pinto_v8/extracted/dataset"
    with (pinto_dir / "dataset-details.csv").open(encoding="utf-8-sig") as f:
        detail = list(csv.DictReader(f, delimiter=";"))
    disks = {
        str((ROOT / r["file"]).relative_to(pinto_dir))
        for r in rows
        if r["dataset"] == "pinto_v8"
    }
    declared = Counter(str(Path(r["Folder"]) / r["FileName"]) for r in detail)
    labels = defaultdict(set)
    for r in detail:
        labels[r["Folder"]].add(r["Key"])
    pinto = dict(
        metadata_rows=len(detail),
        disk_wavs=len(disks),
        duplicate_metadata_paths=sorted(p for p, n in declared.items() if n > 1),
        missing_wavs=sorted(declared.keys() - disks),
        unlisted_wavs=sorted(disks - declared.keys()),
        distinct_keys_per_pressure={p: len(v) for p, v in labels.items()},
        unique_pcm=len({content_key(r) for r in rows if r["dataset"] == "pinto_v8"}),
    )
    with (ROOT / "kad/augmented_audio_list.csv").open(encoding="utf-8-sig") as f:
        names = [r["slice_file_name"] for r in csv.DictReader(f)]
    wav_names = {Path(r["file"]).name for r in rows if r["dataset"] == "kad"}
    return {
        "pinto": pinto,
        "kad_augmentation_list_rows": len(names),
        "kad_augmented_basenames_present": len(
            {Path(p).name for p in names} & wav_names
        ),
    }


def main():
    if {p.name for p in ROOT.iterdir() if p.is_dir()} != SOURCES:
        raise ValueError("Unexpected dataset root. Run in the VPS project directory.")
    files = sorted(p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts)
    audio = [p for p in files if p.suffix.lower() in {".wav", ".m4a"}]
    with ThreadPoolExecutor(max_workers=4) as pool:
        formats = list(pool.map(audio_format, audio))
        inputs = list(zip(audio, formats))
        examples = {}
        for path, fmt in inputs:
            examples.setdefault(fmt, path)
        preflight = list(pool.map(inspect, [(p, fmt) for fmt, p in examples.items()]))
        rows = list(pool.map(inspect, inputs))
    comparisons = disposition(rows)
    by_format = Counter(formats)
    fmt_names = ("container", "codec", "sample_rate", "channels")
    summary = dict(
        scope="Full source decoding and source-file reconciliation. No samples extracted.",
        python=platform.python_version(),
        packages={
            p: version(p)
            for p in [
                "numpy",
                "scipy",
                "soundfile",
                "scikit-learn",
                "pandas",
                "pyarrow",
                "imageio-ffmpeg",
            ]
        },
        ffmpeg=subprocess.check_output([FFMPEG, "-version"], text=True).splitlines()[0],
        preflight=[
            {k: r[k] for k in ("file", *fmt_names, "frames")} for r in preflight
        ],
        formats=[
            dict(zip(fmt_names, k), files=v) for k, v in sorted(by_format.items())
        ],
        audio_files_total=len(rows),
        decode_failures=0,
        all_zero_pcm16_files=sum(r["all_zero_pcm16"] for r in rows),
        datasets={},
        comparisons=comparisons,
        skaid_sessions=skaid_sessions(audio),
        source_tables=source_tables(rows),
        pcm_hash_definition="MD5 of interleaved native channels, round-to-even float*32768 clamped to signed int16 little endian. Compare at equal native rate, channel count and frames.",
        padding_definition="Combined leading and trailing consecutive frames with all channels exactly zero after PCM16 quantization. Does not count ambient room tone.",
    )
    OUT.mkdir(parents=True, exist_ok=True)
    by_path = {r["file"]: r for r in rows}
    for name in sorted(SOURCES):
        subset = [r for r in rows if r["dataset"] == name]
        summary["datasets"][name] = dict(
            files=sum(p.relative_to(ROOT).parts[0] == name for p in files),
            audio_files=len(subset),
            groups=dict(Counter(r["group"] for r in subset)),
            source_status=dict(Counter(r["source_status"] for r in subset)),
            formats=dict(
                Counter(
                    f"{r['codec']} {r['sample_rate']}Hz {r['channels']}ch"
                    for r in subset
                )
            ),
        )
    ledger = OUT / "source_files.jsonl"
    with tempfile.NamedTemporaryFile("w", dir=OUT, delete=False) as f:
        for p in files:
            rel = str(p.relative_to(ROOT))
            record = by_path.get(
                rel,
                {
                    "file": rel,
                    "source_status": "ancillary",
                    "source_status_reason": "Outside the WAV/M4A recording inventory",
                },
            )
            f.write(json.dumps(record, sort_keys=True) + "\n")
    Path(f.name).replace(ledger)
    with ledger.open("rb") as f:
        summary["source_files_jsonl_sha256"] = hashlib.file_digest(
            f, "sha256"
        ).hexdigest()
    with tempfile.NamedTemporaryFile("w", dir=OUT, delete=False) as f:
        json.dump(summary, f, indent=2, sort_keys=True, allow_nan=False)
        f.write("\n")
    Path(f.name).replace(OUT / "source_audit.json")


if __name__ == "__main__":
    main()
