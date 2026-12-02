import hashlib
import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from .ledger import parse_revision
from .pfr import pfr_endpoint
from .runtime import prepare_demo_runtime, render_demo
from .shots import extract_shots
from .target_demo import screen_candidates


SAMPLE_FRACTIONS = (0.08, 0.25, 0.62, 0.70, 0.78, 0.86, 0.93, 0.97)
MAX_SCREENING_ROUNDS = 4


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def ranked_candidates(track):
    observations = [item for item in track["observations"] if "crop" in item]
    return sorted(observations, key=lambda item: (-item["quality_score"], item["frame"]))


def screen_tracks(endpoint, directory, tracks, screen=screen_candidates):
    candidates = {track["id"]: ranked_candidates(track) for track in tracks}
    results = {track["id"]: [] for track in tracks}
    profile_id = None
    for index in range(MAX_SCREENING_ROUNDS):
        remaining = [
            {**ranked[index], "track_id": track_id}
            for track_id, ranked in candidates.items() if index < len(ranked)
            and not any(item["screening"] != "inconclusive" for item in results[track_id])
        ]
        if not remaining:
            break
        batch_directory = directory / f"pfr-round-{index + 1}"
        batch_directory.mkdir()
        for candidate in remaining:
            shutil.copyfile(directory / candidate["crop"], batch_directory / candidate["crop"])
        screen(endpoint, batch_directory, remaining)
        locations = read_json(batch_directory / "pfr-locations.json")
        if profile_id and locations["profile_id"] != profile_id:
            raise ValueError("PFR recognition profile changed across rounds")
        profile_id = locations["profile_id"]
        for item in locations["candidates"]:
            results[item["track_id"]].append({
                **item, "profile_id": locations["profile_id"], "round": index + 1,
            })

    summaries = []
    for track in tracks:
        evidence = results[track["id"]]
        result = evidence[-1]["screening"] if evidence else "inconclusive"
        summaries.append({
            "track_id": track["id"], "screening": result, "evidence": evidence,
            "segments": sorted({item["segment"] for item in track["observations"]}),
        })
    return summaries


def plan_render(tracks, screening):
    by_shot = {}
    for track, result in zip(tracks, screening, strict=True):
        if track["id"] != result["track_id"]:
            raise ValueError("PFR result does not match the local face track")
        if result["screening"] != "risk_detected":
            continue
        hit = result["evidence"][-1]
        anchors = {hit["segment"]: hit}
        for candidate in ranked_candidates(track):
            anchors.setdefault(candidate["segment"], candidate)
        for segment, anchor in anchors.items():
            by_shot.setdefault(segment, []).append({
                **anchor, "track_id": track["id"], "pfr_hit_client_id": hit["client_id"],
                "selection_basis": "pfr_hit" if segment == hit["segment"] else "local_track_match",
            })
    return by_shot


def probe(runtime, source, report):
    runtime.run([
        runtime.bin / "ffprobe.exe", "-v", "error", "-protocol_whitelist", "file",
        "-show_entries",
        "stream=codec_type,width,height,avg_frame_rate,r_frame_rate,start_time,duration,nb_frames",
        "-of", "json", source,
    ], report, 60)
    streams = read_json(report)["streams"]
    video = next((stream for stream in streams if stream["codec_type"] == "video"), None)
    if not video or not video.get("nb_frames") or Fraction(video["avg_frame_rate"]) <= 0:
        raise ValueError("Expected an indexed video stream with a positive frame rate")
    return video, sum(stream["codec_type"] == "audio" for stream in streams)


def ffmpeg(runtime):
    return [runtime.bin / "ffmpeg.exe", "-nostdin", "-hide_banner", "-loglevel", "error", "-n"]


def render_shots(runtime, directory, video, replacement, shots, plan):
    rendered = {}
    for shot in shots:
        anchors = plan.get(shot["segment"], [])
        if not anchors:
            continue
        start, end = shot["start_frame"], shot["last_frame"] + 1
        previous = video
        for index, anchor in enumerate(anchors):
            work = directory / f"shot-{shot['segment']:03d}-pass-{index + 1}"
            work.mkdir()
            selection = [
                "--face-selector-mode", "reference", "--face-selector-order", "left-right",
                "--reference-frame-number", str(anchor["frame"] - (start if index else 0)),
                "--reference-face-position", str(anchor["position"]), "--reference-face-distance", "0.25",
                "--execution-thread-count", "3", "--output-audio-volume", "0",
                "--output-video-quality", "95", "--face-mask-types", "box", "occlusion",
            ]
            if not index:
                selection.extend(["--trim-frame-start", str(start), "--trim-frame-end", str(end)])
            previous = render_demo(runtime, work, previous, replacement, selection)
            info, _ = probe(runtime, previous, work / "video.json")
            if int(info["nb_frames"]) != end - start:
                raise ValueError(f"FaceFusion lost frames in shot {shot['segment']}")
        rendered[shot["segment"]] = previous
    return rendered


def assemble(runtime, directory, source, shots, rendered, video, audio_count):
    original_chunks = []
    chunks = []
    edits = []
    cursor = 0
    for shot in shots:
        clip = rendered.get(shot["segment"])
        if clip is None:
            continue
        if cursor < shot["start_frame"]:
            original_chunks.append((cursor, shot["start_frame"]))
            chunks.append(("original", len(original_chunks)))
        edits.append(clip)
        chunks.append(("edited", len(edits)))
        cursor = shot["last_frame"] + 1
    if cursor < int(video["nb_frames"]):
        original_chunks.append((cursor, int(video["nb_frames"])))
        chunks.append(("original", len(original_chunks)))

    filters = []
    if len(original_chunks) > 1:
        filters.append(f"[0:v]split={len(original_chunks)}" + "".join(
            f"[original_input{index}]" for index in range(1, len(original_chunks) + 1)
        ))
    for index, (start, end) in enumerate(original_chunks, 1):
        label = f"original_input{index}" if len(original_chunks) > 1 else "0:v"
        filters.append(f"[{label}]trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS[original{index}]")
    for index in range(1, len(edits) + 1):
        filters.append(f"[{index}:v]setpts=PTS-STARTPTS[edited{index}]")
    filters.append("".join(f"[{kind}{index}]" for kind, index in chunks) + f"concat=n={len(chunks)}:v=1:a=0[out]")
    filter_file = directory / "assembly.filter"
    filter_file.write_text(";".join(filters), encoding="ascii")

    inputs = [argument for clip in edits for argument in ("-i", clip)]
    audio = ["-map", "0:a", "-c:a", "copy"] if audio_count else []
    output = directory / "swap-preview.mp4"
    runtime.run([
        *ffmpeg(runtime), "-i", source, *inputs, "-/filter_complex", filter_file,
        "-map", "[out]", *audio, "-r", video["avg_frame_rate"], "-c:v", "libx264",
        "-crf", "16", "-pix_fmt", "yuv420p", "-movflags", "+faststart", output,
    ], directory / "assemble.log", 900)
    comparison = directory / "before-after.mp4"
    runtime.run([
        *ffmpeg(runtime), "-i", source, "-i", output, "-filter_complex",
        "[0:v]scale=-2:720[before];[1:v]scale=-2:720[after];[before][after]hstack=shortest=1[compare]",
        "-map", "[compare]", *audio, "-c:v", "libx264", "-crf", "18",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", comparison,
    ], directory / "comparison.log", 900)
    return output, comparison


def verify_streams(runtime, directory, paths):
    videos = {}
    hashes = {}
    for name, path in paths.items():
        video, audio_count = probe(runtime, path, directory / f"{name}-video.json")
        videos[name] = video
        hashes[name] = []
        for index in range(audio_count):
            report = directory / f"{name}-audio-{index}.sha256"
            runtime.run([
                *ffmpeg(runtime), "-i", path, "-map", f"0:a:{index}", "-c:a", "copy",
                "-f", "hash", "-hash", "sha256", "-",
            ], report, 60)
            hashes[name].append(report.read_text(encoding="utf-8").strip())
    for key in ("width", "height", "avg_frame_rate", "nb_frames", "duration", "start_time"):
        if videos["original"].get(key) != videos["preview"].get(key):
            raise ValueError(f"Edited stream differs from original: {key}")
    if videos["comparison"]["nb_frames"] != videos["original"]["nb_frames"]:
        raise ValueError("Comparison lost frames")
    if any(values != hashes["original"] for values in hashes.values()):
        raise ValueError("An original encoded audio stream changed")
    return {"video": videos["preview"], "audio_hashes": hashes["preview"]}


def verify_face_selection(runtime, directory, output, shots, detected, plan):
    sources = {sample["frame"]: sample["image"] for sample in shots["samples"]}
    planned = {}
    for segment, anchors in plan.items():
        for anchor in anchors:
            planned[anchor["frame"]] = {item["track_id"] for item in plan[segment]}
    observations = {frame: [] for frame in planned}
    for track in detected["tracks"]:
        for item in track["observations"]:
            frame = item["frame"]
            if frame in planned:
                observations[frame].append({
                    "track_id": track["id"], "target": track["id"] in planned[frame],
                    "bounding_box": item["bounding_box"],
                })
    frames = sorted(planned)
    selection = "+".join(f"eq(n,{frame})" for frame in frames)
    filter_path = directory / "verify-select.filter"
    filter_path.write_text(f"select='{selection}'", encoding="ascii")
    runtime.run([
        *ffmpeg(runtime), "-i", output, "-/filter:v", filter_path, "-fps_mode", "passthrough",
        "-frames:v", len(frames), "-start_number", "1", directory / "verify-%06d.png",
    ], directory / "verify-select.log", 90)
    write_json(directory / "face-check-input.json", [{
        "frame": frame, "source": sources[frame], "preview": f"verify-{index:06d}.png",
        "faces": observations[frame],
    } for index, frame in enumerate(frames, 1)])
    runtime.run([
        runtime.python, "-X", "utf8", "-B", "-s", Path(__file__).with_name("preview_worker.py"),
        runtime.engine, directory, "verify",
    ], directory / "verify-faces.log", 90)
    return read_json(directory / "face-check.json")


def file_sha256(path):
    with path.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest()


def run_preview(root, source, replacement=None, person_changes=(), *, requirement=None, simulated_screen=None):
    if requirement is not None:
        if not requirement["id"].strip():
            raise ValueError("Requirement ID must not be empty")
        parse_revision(requirement["revision"])
    simulation = simulated_screen is not None
    directory = Path(root).resolve() / "runs" / ("demo" if simulation else "review") / f"PREVIEW-{uuid4().hex[:12]}"
    directory.mkdir(parents=True)
    receipt = directory / "receipt.json"
    report = {
        "status": "in_progress", "stage": "preflight", "directory": str(directory),
        "simulation": simulation, "screening_source": "fixture" if simulation else "live_pfr",
        "requirement": requirement, "submitted_to_requirement": False, "preview_created": False,
        "timing_seconds": {},
    }
    write_json(receipt, report)
    try:
        return create_preview(root, source, replacement, person_changes, simulated_screen, directory, report)
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as failure:
        report.update(status="failed", error=str(failure))
        write_json(receipt, report)
        raise ValueError(f"Preview failed at {report['stage']}: {failure}; see {receipt}") from failure


def create_preview(root, source, replacement, person_changes, simulated_screen, directory, report):
    runtime, fixtures = prepare_demo_runtime(root)
    source = Path(source).resolve(strict=True)
    if not source.is_file() or source.suffix.lower() not in {".mp4", ".mov", ".m4v"}:
        raise ValueError("Pass a local MP4 or MOV video")
    replacement = Path(replacement).resolve(strict=True) if replacement else fixtures / "synthetic_default.png"
    if not replacement.is_file() or replacement.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise ValueError("Pass a local replacement image")
    video, audio_count = probe(runtime, source, directory / "input.json")
    if Fraction(video["avg_frame_rate"]) != Fraction(video["r_frame_rate"]):
        raise ValueError(f"Normalize variable-frame-rate input before editing; see {directory}")
    report.update(
        source=str(source), source_sha256=file_sha256(source),
        replacement=str(replacement), replacement_sha256=file_sha256(replacement),
    )
    started = perf_counter()

    def advance(stage):
        nonlocal started
        report["timing_seconds"][report["stage"]] = round(perf_counter() - started, 2)
        report["stage"] = stage
        write_json(directory / "receipt.json", report)
        started = perf_counter()

    advance("sampling")
    shots = extract_shots(runtime, source, directory, person_changes, SAMPLE_FRACTIONS)
    if shots["frame_count"] != int(video["nb_frames"]):
        raise ValueError(f"Scene timeline and video frame totals differ; see {directory}")
    report.update(shot_count=len(shots["segments"]), sampled_frames=len(shots["samples"]))
    advance("face_detection")
    runtime.run([
        runtime.python, "-X", "utf8", "-B", "-s", Path(__file__).with_name("preview_worker.py"),
        runtime.engine, directory,
    ], directory / "detect.log", 900)
    detected = read_json(directory / "tracks.json")
    advance("pfr")
    endpoint = "" if simulated_screen else pfr_endpoint(root)
    screening = screen_tracks(endpoint, directory, detected["tracks"], simulated_screen or screen_candidates)
    detected_segments = {segment for result in screening for segment in result["segments"]}
    empty_frames = set(detected["empty_samples"])
    report.update(
        pfr_images=sum(len(item["evidence"]) for item in screening), screening=screening,
        shots_without_detected_faces=[
            shot["segment"] for shot in shots["segments"] if shot["segment"] not in detected_segments
        ],
        samples_without_detected_faces=[sample for sample in shots["samples"] if sample["frame"] in empty_frames],
        inconclusive_tracks=[
            {"track_id": item["track_id"], "segments": item["segments"]}
            for item in screening if item["screening"] == "inconclusive"
        ],
    )
    report["review_required"] = bool(
        not screening or report["inconclusive_tracks"] or report["samples_without_detected_faces"]
        or report["shots_without_detected_faces"]
    )
    advance("planning")

    plan = plan_render(detected["tracks"], screening)
    if not plan:
        report["status"] = "review_required" if report["review_required"] else "no_match_no_render"
        advance("complete")
        return report

    report["render_plan"] = plan
    advance("facefusion")
    rendered = render_shots(runtime, directory, source, replacement, shots["segments"], plan)
    advance("assembly")
    output, comparison = assemble(runtime, directory, source, shots["segments"], rendered, video, audio_count)
    if file_sha256(source) != report["source_sha256"] or file_sha256(replacement) != report["replacement_sha256"]:
        raise ValueError("Source video or replacement image changed during preview")
    report.update(preview_created=True, preview=str(output), comparison=str(comparison),
                  preview_sha256=file_sha256(output))
    advance("verification")
    report["verification"] = verify_streams(runtime, directory, {
        "original": source, "preview": output, "comparison": comparison,
    })
    checks = verify_face_selection(runtime, directory, output, shots, detected, plan)
    report["verification"]["face_checks"] = checks
    faces = [face for check in checks for face in check["faces"]]
    passed = any(face["target"] for face in faces) and all(face["passed"] for face in faces)
    report.update(
        status=("preview_needs_quality_review" if not passed else
                "preview_needs_coverage_review" if report["review_required"] else "local_preview_created"),
        review_required=report["review_required"] or not passed,
    )
    advance("complete")
    return report
