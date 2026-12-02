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


def extract_shots(runtime, source, directory, person_changes=(), fractions=()):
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
    result = plan_shots(metadata.read_text(encoding="utf-8"), person_changes)
    segments = result["segments"]
    samples = segments
    if fractions:
        samples = []
        timestamps = [float(match[2]) for match in FRAME_METADATA.finditer(metadata.read_text(encoding="utf-8"))]
        for segment in segments:
            start = segment["start_frame"]
            span = segment["last_frame"] - start
            frames = {segment["frame"], *(start + round(span * fraction) for fraction in fractions)}
            for frame in sorted(frames):
                image = f"sample-{len(samples) + 1:06d}.png"
                samples.append({
                    "segment": segment["segment"], "frame": frame, "seconds": timestamps[frame],
                    "image": image,
                })
                if frame == segment["frame"]:
                    segment["image"] = image
        result["samples"] = samples
    selection = "+".join(f"eq(n,{sample['frame']})" for sample in samples)
    filter_file = directory / "select.filter"
    filter_file.write_text(f"select='{selection}'", encoding="ascii")
    runtime.run([
        *ffmpeg, "-/filter:v", filter_file, "-fps_mode", "passthrough",
        "-frames:v", len(samples), "-start_number", "1", directory / "sample-%06d.png",
    ], directory / "sample.log", 900)
    if any(not (directory / sample["image"]).is_file() for sample in samples):
        raise ValueError("FFmpeg did not extract every selected frame")
    result["input"] = str(source)
    (directory / "shots.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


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
