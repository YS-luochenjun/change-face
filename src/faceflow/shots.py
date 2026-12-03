import json
import math
import re
import tempfile
from bisect import bisect_left
from pathlib import Path

from .runtime import LocalRuntime


CUT_THRESHOLD = 10
FRAME_METADATA = re.compile(
    r"^frame:(\d+)[ \t]+pts:\S+[ \t]+pts_time:(\S+)[ \t]*\n"
    r"lavfi\.scd\.score=(\S+)[ \t]*$",
    re.MULTILINE,
)


def plan_shots(metadata, person_changes=()):
    timestamps = []
    boundaries = {0: ["video_start"]}
    for match in FRAME_METADATA.finditer(metadata):
        index, timestamp, score = int(match[1]), float(match[2]), float(match[3])
        if (
            index != len(timestamps) or not math.isfinite(timestamp)
            or not math.isfinite(score) or (timestamps and timestamp < timestamps[-1])
        ):
            raise ValueError("Invalid FFmpeg scene timeline")
        timestamps.append(timestamp)
        if index and score >= CUT_THRESHOLD:
            boundaries[index] = ["scene_cut"]
    if not timestamps or len(timestamps) != metadata.count("lavfi.scd.score="):
        raise ValueError("Incomplete FFmpeg scene timeline")

    for seconds in sorted(set(person_changes)):
        if not math.isfinite(seconds) or not 0 < seconds <= timestamps[-1]:
            raise ValueError(f"Person change must fall within the video: {seconds}")
        index = bisect_left(timestamps, seconds)
        reasons = boundaries.setdefault(index, [])
        if "person_change" not in reasons:
            reasons.append("person_change")

    starts = sorted(boundaries)
    segments = []
    for number, (start, stop) in enumerate(zip(starts, [*starts[1:], len(timestamps)]), 1):
        sample = (start + stop - 1) // 2
        segments.append({
            "segment": number, "start_frame": start, "last_frame": stop - 1,
            "start_seconds": timestamps[start], "last_frame_seconds": timestamps[stop - 1],
            "start_reasons": boundaries[start], "frame": sample, "seconds": timestamps[sample],
            "image": f"sample-{number:06d}.png",
        })
    return {"threshold": CUT_THRESHOLD, "frame_count": len(timestamps), "segments": segments}


def extract_shots(runtime, source, directory, person_changes=(), *, sample_interval=None):
    ffmpeg = [
        runtime.bin / "ffmpeg.exe", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
        "-protocol_whitelist", "file", "-i", source, "-map", "0:V:0",
    ]
    metadata = directory / "scene-timeline.log"
    runtime.run([
        *ffmpeg, "-vf",
        f"setpts=PTS-STARTPTS,scale=320:320:force_original_aspect_ratio=decrease,scdet=t={CUT_THRESHOLD},"
        "metadata=mode=print:key=lavfi.scd.score:file=-",
        "-fps_mode", "passthrough", "-f", "null", "-",
    ], metadata, 900)
    metadata_text = metadata.read_text(encoding="utf-8")
    result = plan_shots(metadata_text, person_changes)
    segments = result["segments"]
    samples = segments
    if sample_interval is not None:
        samples = []
        timestamps = [float(match[2]) for match in FRAME_METADATA.finditer(metadata_text)]
        for segment in segments:
            start = segment["start_frame"]
            frame_count = segment["last_frame"] - start + 1
            seconds = segment["last_frame_seconds"] - segment["start_seconds"]
            count = min(frame_count, max(3, math.ceil(seconds / sample_interval)))
            frames = {
                start + (frame_count * (2 * index + 1) - 1) // (2 * count) for index in range(count)
            }
            frames.add(segment["frame"])
            for frame in sorted(frames):
                image = f"sample-{len(samples) + 1:06d}.png"
                samples.append({
                    "segment": segment["segment"], "frame": frame, "seconds": timestamps[frame],
                    "image": image,
                })
                if frame == segment["frame"]:
                    segment["image"] = image
        result["samples"] = samples
    extract_frames(runtime, source, directory, samples, "sample", 1)
    result["input"] = str(source)
    (directory / "shots.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def extract_frames(runtime, source, directory, samples, prefix, start_number):
    selection = "+".join(f"eq(n,{sample['frame']})" for sample in samples)
    filter_file = directory / f"{prefix}.filter"
    filter_file.write_text(f"select='{selection}'", encoding="ascii")
    runtime.run([
        runtime.bin / "ffmpeg.exe", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-y",
        "-protocol_whitelist", "file", "-i", source, "-map", "0:V:0",
        "-/filter:v", filter_file, "-fps_mode", "passthrough",
        "-frames:v", len(samples), "-start_number", start_number, directory / f"{prefix}-%06d.png",
    ], directory / f"{prefix}.log", 900)
    if any(not (directory / sample["image"]).is_file() for sample in samples):
        raise ValueError("FFmpeg did not extract every selected frame")


def supplement_samples(runtime, source, directory, shots, gaps, *, limit=24, per_shot=4):
    samples = shots["samples"]
    timestamps = [float(match[2]) for match in FRAME_METADATA.finditer(
        (directory / "scene-timeline.log").read_text(encoding="utf-8")
    )]
    if len(timestamps) != shots["frame_count"]:
        raise ValueError("Supplemental sampling requires the original scene timeline")
    additional = []
    for shot in shots["segments"]:
        segment = shot["segment"]
        if segment not in gaps or len(additional) >= limit:
            continue
        existing = {sample["frame"] for sample in samples if sample["segment"] == segment}
        ordered = [shot["start_frame"], *sorted(existing), shot["last_frame"]]
        candidates = []
        for first, last in zip(ordered, ordered[1:]):
            middle = (first + last) // 2
            if middle not in existing:
                candidates.append((last - first, middle))
        frames = sorted(frame for _, frame in sorted(candidates, key=lambda item: (-item[0], item[1]))[
            :min(per_shot, limit - len(additional))
        ])
        for frame in frames:
            additional.append({
                "segment": segment, "frame": frame, "seconds": timestamps[frame],
                "image": f"supplement-{len(additional) + 1:06d}.png",
            })
    if additional:
        extract_frames(runtime, source, directory, additional, "supplement", 1)
        shots["samples"] = sorted([*samples, *additional], key=lambda sample: sample["frame"])
    return len(additional)


def review_shots(root, file, person_changes=()):
    source = Path(file).absolute()
    if not source.is_file():
        raise ValueError("Expected a local video file")
    runtime = LocalRuntime(root)
    if not (runtime.bin / "ffmpeg.exe").is_file():
        raise ValueError("Local FFmpeg is missing. Run setup.ps1 first.")
    parent = runtime.root / "runs/review"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="SHOTS-", dir=parent))
    result = extract_shots(runtime, source, directory, person_changes)
    return {**result, "directory": str(directory)}
