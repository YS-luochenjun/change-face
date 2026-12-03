import hashlib
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from tempfile import mkdtemp
from time import perf_counter
from uuid import uuid4

from .ledger import Ledger
from .pfr import PfrClient, pfr_endpoint, screen_candidates
from .presets import DEFAULT_PRESET_ID, list_presets, resolve_preset
from .runtime import prepare_demo_runtime, render_demo
from .shots import extract_shots, supplement_samples


PREVIEW_SAMPLE_INTERVAL_SECONDS = 2.5
MAX_SCREENING_ROUNDS = 4
MIN_SAME_SHOT_RECHECK_SECONDS = 0.5


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    temporary = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


@contextmanager
def run_lock(directory):
    with (directory / "run.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as failure:
            raise ValueError(f"Another process owns this run: {directory}") from failure
        yield


def ranked_candidates(track):
    observations = [item for item in track["observations"] if "crop" in item]
    return sorted(observations, key=lambda item: (-item["quality_score"], item["frame"]))


def track_screening(evidence):
    if evidence and evidence[-1]["screening"] == "risk_detected":
        return "risk_detected"
    if sum(item["screening"] == "no_high_match_reported" for item in evidence) >= 2:
        return "no_high_match_reported"
    return "inconclusive"


def next_screening_candidate(ranked, evidence):
    if track_screening(evidence) != "inconclusive":
        return None
    sent = {item["client_id"] for item in evidence}
    available = [candidate for candidate in ranked if candidate["client_id"] not in sent]
    negative = next((item for item in evidence if item["screening"] == "no_high_match_reported"), None)
    tried_segments = {item["segment"] for item in evidence}
    for candidate in available:
        if candidate["segment"] not in tried_segments:
            return candidate
    if negative is None:
        return next(iter(available), None)
    return next((
        candidate for candidate in available
        if candidate["segment"] != negative["segment"]
        or abs(candidate["seconds"] - negative["seconds"]) >= MIN_SAME_SHOT_RECHECK_SECONDS
    ), None)


def screen_tracks(check, directory, tracks, screen=screen_candidates):
    candidates = {track["id"]: ranked_candidates(track) for track in tracks}
    results = {track["id"]: [] for track in tracks}
    profile_id = None
    batch_count = 0
    for index in range(MAX_SCREENING_ROUNDS):
        remaining = []
        for track_id, ranked in candidates.items():
            candidate = next_screening_candidate(ranked, results[track_id])
            if candidate is not None:
                remaining.append({**candidate, "track_id": track_id})
        if not remaining:
            break
        batch_directory = directory / f"pfr-round-{index + 1}"
        batch_directory.mkdir(exist_ok=True)
        locations, batches = screen(check, batch_directory, remaining, crop_directory=directory)
        batch_count += batches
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
        summaries.append({
            "track_id": track["id"], "screening": track_screening(evidence), "evidence": evidence,
            "segments": sorted({item["segment"] for item in track["observations"]}),
        })
    return summaries, batch_count


def plan_render(tracks, screening):
    by_shot = {}
    for track, result in zip(tracks, screening, strict=True):
        if track["id"] != result["track_id"]:
            raise ValueError("PFR result does not match the local face track")
        if result["screening"] != "risk_detected":
            continue
        hit = result["evidence"][-1]
        hit_candidate = next(item for item in ranked_candidates(track) if item["client_id"] == hit["client_id"])
        anchors = {hit["segment"]: hit_candidate | hit}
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


def assign_replacements(root, plan, replacement, preset_id, track_presets):
    targets = {}
    for anchors in plan.values():
        for anchor in anchors:
            track_id = anchor["track_id"]
            if track_id not in targets or anchor.get("selection_basis") == "pfr_hit":
                targets[track_id] = anchor
    unknown = track_presets.keys() - targets.keys()
    if unknown:
        raise ValueError(f"No render target for track(s): {', '.join(map(str, sorted(unknown)))}")
    if not targets:
        return {}
    if replacement is not None:
        replacement_path = Path(replacement).resolve(strict=True)
        if not replacement_path.is_file() or replacement_path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise ValueError("Pass a local replacement image")
        replacement_info = {"sha256": file_sha256(replacement_path), "selection": "provided"}
    assignments = {}
    for track_id, anchor in sorted(targets.items()):
        if track_id in track_presets:
            image, info = resolve_preset(root, track_presets[track_id])
        elif replacement is not None:
            image, info = replacement_path, replacement_info
        elif preset_id == "auto":
            filters = anchor.get("preset_filters", {})
            matches = list_presets(root, **filters) if len(filters) == 3 else []
            if not matches:
                raise ValueError(f"No matching portrait in the catalog for track {track_id}")
            image, info = resolve_preset(root, matches[0]["id"])
            info["selection"] = "auto"
        else:
            image, info = resolve_preset(root, preset_id)
        assignments[track_id] = {**info, "path": str(image)}
    return assignments


def render_shots(runtime, directory, video, shots, plan, assignments):
    rendered = {}
    sources = {sample["frame"]: sample["image"] for sample in shots["samples"]}
    for shot in shots["segments"]:
        anchors = plan.get(shot["segment"], [])
        if not anchors:
            continue
        start, end = shot["start_frame"], shot["last_frame"] + 1
        prefix = f"shot-{shot['segment']:03d}"
        work = directory / prefix
        anchor_spec = [
            {
                "track_id": anchor["track_id"], "position": anchor["position"],
                "bounding_box": anchor["bounding_box"], "reference": str(directory / sources[anchor["frame"]]),
                "replacement": assignments[anchor["track_id"]]["path"],
            } for anchor in anchors
        ]
        checkpoint = work / "checkpoint.json"
        signature = {
            "anchors": anchor_spec, "start": start, "end": end,
            "portraits": [assignments[anchor["track_id"]]["sha256"] for anchor in anchors],
        }
        if checkpoint.is_file():
            saved = read_json(checkpoint)
            output = work / saved["output"]
            if (output.resolve().is_relative_to(work.resolve()) and saved["signature"] == signature
                    and output.is_file() and file_sha256(output) == saved["sha256"]):
                rendered[shot["segment"]] = output
                continue
        work.mkdir(exist_ok=True)
        attempt = work if not (work / "anchors.json").exists() else Path(mkdtemp(dir=work, prefix="attempt-"))
        anchor_file = attempt / "anchors.json"
        write_json(anchor_file, anchor_spec)
        selection = [
            "--face-detector-model", "yolo_face", "--face-detector-size", "640x640",
            "--face-landmarker-model", "2dfan4", "--execution-thread-count", "3",
            "--output-audio-volume", "0", "--output-video-quality", "95", "--face-mask-types", "box", "occlusion",
            "--trim-frame-start", str(start), "--trim-frame-end", str(end),
        ]
        output = render_demo(
            runtime, attempt, video, assignments[anchors[0]["track_id"]]["path"], selection, anchors=anchor_file,
        )
        info, _ = probe(runtime, output, attempt / "video.json")
        if int(info["nb_frames"]) != end - start:
            raise ValueError(f"FaceFusion lost frames in shot {shot['segment']}")
        write_json(checkpoint, {
            "signature": signature, "output": output.relative_to(work).as_posix(), "sha256": file_sha256(output),
        })
        rendered[shot["segment"]] = output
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
    make_comparison(runtime, source, output, comparison, video["avg_frame_rate"], audio)
    return output, comparison


def make_comparison(runtime, source, output, comparison, frame_rate, audio):
    align = f"settb=1/({frame_rate}),setpts=N,scale=-2:720"
    runtime.run([
        *ffmpeg(runtime), "-i", source, "-i", output, "-filter_complex",
        f"[0:v]{align}[before];[1:v]{align}[after];[before][after]hstack=shortest=1[compare]",
        "-map", "[compare]", *audio, "-c:v", "libx264", "-crf", "18",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", comparison,
    ], comparison.with_name("comparison.log"), 900)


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


def verify_face_selection(runtime, directory, output, shots, detected, plan, *, evidence_directory=None):
    evidence_directory = evidence_directory or directory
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
    filter_path = evidence_directory / "verify-select.filter"
    filter_path.write_text(f"select='{selection}'", encoding="ascii")
    runtime.run([
        *ffmpeg(runtime), "-i", output, "-/filter:v", filter_path, "-fps_mode", "passthrough",
        "-frames:v", len(frames), "-start_number", "1", evidence_directory / "verify-%06d.png",
    ], evidence_directory / "verify-select.log", 90)
    write_json(evidence_directory / "face-check-input.json", [{
        "frame": frame, "source": str(directory / sources[frame]), "preview": f"verify-{index:06d}.png",
        "faces": observations[frame],
    } for index, frame in enumerate(frames, 1)])
    runtime.run([
        runtime.python, "-X", "utf8", "-B", "-s", Path(__file__).with_name("preview_worker.py"),
        runtime.engine, evidence_directory, "verify",
    ], evidence_directory / "verify-faces.log", 90)
    return read_json(evidence_directory / "face-check.json")


def file_sha256(path):
    with path.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest()


def detection_gaps(shots, detected):
    empty = set(detected["empty_samples"])
    gaps = {sample["segment"] for sample in shots["samples"] if sample["frame"] in empty}
    for track in detected["tracks"]:
        ranked = ranked_candidates(track)
        if not ranked or not any(
            item["segment"] != ranked[0]["segment"]
            or abs(item["seconds"] - ranked[0]["seconds"]) >= MIN_SAME_SHOT_RECHECK_SECONDS
            for item in ranked[1:]
        ):
            gaps.update(item["segment"] for item in track["observations"])
    return gaps


def detect_samples(runtime, directory):
    runtime.run([
        runtime.python, "-X", "utf8", "-B", "-s", Path(__file__).with_name("preview_worker.py"),
        runtime.engine, directory,
    ], directory / "detect.log", 900)
    return read_json(directory / "tracks.json")


def check_requirement(root, requirement, simulation):
    if requirement is None:
        return None
    if not requirement["id"].strip():
        raise ValueError("Requirement ID must not be empty")
    ledger_path = root / ("runs/demo" if simulation else "state") / "ledger.sqlite3"
    with Ledger(ledger_path, read_only=True) as ledger:
        return ledger.current_requirement(requirement["id"], requirement["revision"], requirement.get("evidence_version"))


def run_preview(root, source, replacement=None, person_changes=(), *, requirement=None, simulated_screen=None,
                preset_id=DEFAULT_PRESET_ID, track_presets=None, render_local=False, defer_render=False):
    root = Path(root).resolve()
    simulation = simulated_screen is not None
    current = check_requirement(root, requirement, simulation)
    if requirement is not None:
        requirement = {**requirement, "revision": current["revision"]}
    source_digest = None
    supplied = None
    if defer_render:
        source = Path(source).resolve(strict=True)
        if not source.is_file() or source.suffix.lower() not in {".mp4", ".mov", ".m4v"}:
            raise ValueError("Pass a local MP4 or MOV video")
        source_digest = file_sha256(source)
        if replacement is not None:
            image = Path(replacement).resolve(strict=True)
            if not image.is_file() or image.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                raise ValueError("Pass a local replacement image")
            supplied = {"path": str(image), "sha256": file_sha256(image)}
    run_key = uuid4().hex
    if defer_render and not simulation:
        identity = json.dumps([requirement, source_digest, list(person_changes)], sort_keys=True)
        run_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    directory = root / "runs" / ("demo" if simulation else "review") / f"PREVIEW-{run_key[:12]}"
    directory.mkdir(parents=True, exist_ok=True)
    with run_lock(directory):
        return prepare_run(root, source, replacement, person_changes, simulated_screen, preset_id, track_presets,
                           requirement, current, render_local, defer_render, source_digest, supplied, directory)


def prepare_run(root, source, replacement, person_changes, simulated_screen, preset_id, track_presets,
                requirement, current, render_local, defer_render, source_digest, supplied, directory):
    receipt = directory / "receipt.json"
    simulation = simulated_screen is not None
    if receipt.is_file():
        report = read_json(receipt)
        if report["supplied_replacement"] != supplied:
            raise ValueError(f"Run already prepared with a different portrait input; see {receipt}")
        stage = report["stage"]
        can_resume = stage in {"preflight", "sampling", "face_detection"} or (
            stage == "pfr" and report.get("analysis_sha256")
        )
        if not can_resume:
            if report["status"] == "failed":
                raise ValueError(f"Run failed at {stage}; inspect {receipt}")
            return report
        report.pop("error", None)
        report["status"] = "in_progress"
    else:
        report = {
            "status": "in_progress", "stage": "preflight", "directory": str(directory),
            "started_at": datetime.now(UTC).isoformat(),
            "simulation": simulation, "screening_source": "fixture" if simulation else "live_pfr",
            "requirement": requirement, "submitted_to_requirement": False, "preview_created": False,
            "requirement_code": current["code"] if current is not None else None,
            "render_requested": simulation or render_local or defer_render, "face_swap_rendered": False,
            "defer_render": defer_render, "supplied_replacement": supplied, "timing_seconds": {},
        }
        if source_digest:
            report["source_sha256"] = source_digest
    write_json(receipt, report)
    try:
        return create_preview(
            root, source, replacement, person_changes, simulated_screen, preset_id, track_presets or {}, directory, report,
        )
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as failure:
        report.update(status="failed", error=str(failure))
        write_json(receipt, report)
        raise ValueError(f"Preview failed at {report['stage']}: {failure}; see {receipt}") from failure


def create_preview(root, source, replacement, person_changes, simulated_screen, preset_id, track_presets, directory, report):
    runtime, _ = prepare_demo_runtime(root)
    source = Path(source).resolve(strict=True)
    if not source.is_file() or source.suffix.lower() not in {".mp4", ".mov", ".m4v"}:
        raise ValueError("Pass a local MP4 or MOV video")
    if report.get("source_sha256") and report["source_sha256"] != file_sha256(source):
        raise ValueError("Source video changed before screening")
    report.update(source=str(source), source_sha256=report.get("source_sha256") or file_sha256(source))
    started = perf_counter()

    def advance(stage):
        nonlocal started
        previous = report["stage"]
        report["timing_seconds"][previous] = round(report["timing_seconds"].get(previous, 0) + perf_counter() - started, 2)
        report["stage"] = stage
        if stage == "complete":
            report["finished_at"] = datetime.now(UTC).isoformat()
        write_json(directory / "receipt.json", report)
        started = perf_counter()

    endpoint = pfr_endpoint(root) if simulated_screen is None else None
    endpoint_digest = hashlib.sha256(endpoint.encode("utf-8")).hexdigest() if endpoint else None
    if report["stage"] == "pfr":
        if endpoint_digest != report["pfr_endpoint_sha256"] or any(
            file_sha256(directory / name) != digest for name, digest in report["analysis_sha256"].items()
        ):
            raise ValueError("PFR destination or local analysis changed since screening started")
        shots = read_json(directory / "shots.json")
        detected = read_json(directory / "tracks.json")
    else:
        video, audio_count = probe(runtime, source, directory / "input.json")
        if Fraction(video["avg_frame_rate"]) != Fraction(video["r_frame_rate"]):
            raise ValueError(f"Normalize variable-frame-rate input before editing; see {directory}")
        advance("sampling")
        shots = extract_shots(runtime, source, directory, person_changes, sample_interval=PREVIEW_SAMPLE_INTERVAL_SECONDS)
        if shots["frame_count"] != int(video["nb_frames"]):
            raise ValueError(f"Scene timeline and video frame totals differ; see {directory}")
        advance("face_detection")
        detected = detect_samples(runtime, directory)
        if report["defer_render"] and not report["simulation"]:
            gaps = detection_gaps(shots, detected)
            additional = supplement_samples(runtime, source, directory, shots, gaps) if gaps else 0
            if additional:
                write_json(directory / "shots.json", shots)
                detected = detect_samples(runtime, directory)
            report["supplemental_frames"] = additional
        report.update(shot_count=len(shots["segments"]), sampled_frames=len(shots["samples"]))
        if report["defer_render"] and not report["simulation"]:
            evidence = {"input.json", "shots.json", "tracks.json"}
            evidence.update(sample["image"] for sample in shots["samples"])
            evidence.update(item["crop"] for track in detected["tracks"] for item in ranked_candidates(track))
            report.update(pfr_endpoint_sha256=endpoint_digest, analysis_sha256={
                name: file_sha256(directory / name) for name in sorted(evidence)
            })
        if file_sha256(source) != report["source_sha256"]:
            raise ValueError("Source video changed during local analysis")
        advance("pfr")
    if simulated_screen is None:
        client = PfrClient(endpoint)
        screening, batch_count = screen_tracks(client.check_images, directory, detected["tracks"])
    else:
        screening, batch_count = screen_tracks(None, directory, detected["tracks"], simulated_screen)
    detected_segments = {segment for result in screening for segment in result["segments"]}
    empty_frames = set(detected["empty_samples"])
    report.update(
        coverage_scope="sampled_frames", review_required=True,
        pfr_images=sum(len(item["evidence"]) for item in screening), pfr_batches=batch_count, screening=screening,
        shots_without_detected_faces=[
            shot["segment"] for shot in shots["segments"] if shot["segment"] not in detected_segments
        ],
        samples_without_detected_faces=[sample for sample in shots["samples"] if sample["frame"] in empty_frames],
        inconclusive_tracks=[
            {"track_id": item["track_id"], "segments": item["segments"]}
            for item in screening if item["screening"] == "inconclusive"
        ],
    )
    coverage_gaps = bool(
        not screening or report["inconclusive_tracks"] or report["samples_without_detected_faces"]
        or report["shots_without_detected_faces"]
    )
    if not report["defer_render"] or report["simulation"]:
        advance("planning")

    if file_sha256(source) != report["source_sha256"]:
        raise ValueError("Source video changed during screening")
    if not report["render_requested"]:
        has_hit = any(item["screening"] == "risk_detected" for item in screening)
        report["status"] = "review_required" if has_hit or coverage_gaps else "no_match_in_samples"
        advance("complete")
        return report

    plan = plan_render(detected["tracks"], screening)
    if not plan:
        report["status"] = "review_required" if coverage_gaps else "no_match_in_samples"
        if not coverage_gaps:
            report.update(output=str(source), output_is_source=True)
        advance("complete")
        return report

    if report["defer_render"]:
        targets = [
            {
                "track_id": anchor["track_id"], "pfr_hit_crop": anchor["crop"], "segment": anchor["segment"],
                "seconds": anchor["seconds"], "visual_hints": anchor.get("preset_filters", {}),
            } for anchors in plan.values() for anchor in anchors if anchor["selection_basis"] == "pfr_hit"
        ]
        inputs = {sample["frame"]: sample["image"] for sample in shots["samples"]}
        pinned = {"tracks.json", "shots.json", "input.json"}
        pinned.update(inputs[anchor["frame"]] for anchors in plan.values() for anchor in anchors)
        pinned.update(target["pfr_hit_crop"] for target in targets)
        report.update(
            status="awaiting_codex_selection", targets=sorted(targets, key=lambda item: item["track_id"]),
            prepared_sha256={name: file_sha256(directory / name) for name in sorted(pinned)},
            selection_started_at=datetime.now(UTC).isoformat(),
        )
        advance("codex_selection")
        return report

    assignments = assign_replacements(root, plan, replacement, preset_id, track_presets)
    return render_preview(runtime, directory, source, report, shots, detected, plan, assignments, video, audio_count, advance)


def preview_directory(root, run_id):
    if not re.fullmatch(r"PREVIEW-[0-9a-f]{12}", run_id):
        raise ValueError("Pass a PREVIEW run ID")
    for scope in ("review", "demo"):
        parent = Path(root).resolve() / "runs" / scope
        directory = parent / run_id
        if directory.is_dir() and directory.resolve().parent == parent:
            return directory
    raise ValueError(f"Run not found: {run_id}")


def codex_replacements(root, report, plan, choices):
    if choices.get("run_id") != Path(report["directory"]).name:
        raise ValueError("Portrait choices belong to a different run")
    items = choices.get("tracks")
    if not isinstance(items, list):
        raise ValueError("Expected a list of track choices")
    supplied = report["supplied_replacement"]
    target_ids = {item["track_id"] for item in report["targets"]}
    by_track = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Expected a track choice object")
        track_id, portrait, reason = item.get("track_id"), item.get("preset_id"), item.get("reason")
        if type(track_id) is not int or track_id not in target_ids or track_id in by_track:
            raise ValueError("Choose once for each PFR-confirmed track")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"Record a visual selection reason for track {track_id}")
        if (supplied and portrait != "provided") or (
            not supplied and (not isinstance(portrait, str) or not re.fullmatch(r"portrait-\d{2}", portrait))
        ):
            raise ValueError("Use the supplied portrait, or choose a portrait ID from the catalog")
        by_track[track_id] = {"preset_id": portrait, "reason": reason.strip()}
    if by_track.keys() != target_ids:
        raise ValueError("Choose once for each PFR-confirmed track")
    if supplied and file_sha256(Path(supplied["path"])) != supplied["sha256"]:
        raise ValueError("The supplied portrait changed since prepare")
    presets = {} if supplied else {track_id: item["preset_id"] for track_id, item in by_track.items()}
    assignments = assign_replacements(root, plan, supplied["path"] if supplied else None, "auto", presets)
    return {track_id: {**item, "selection": "provided" if supplied else "codex",
                       "reason": by_track[track_id]["reason"]} for track_id, item in assignments.items()}


def render_prepared(root, run_id, choices):
    directory = preview_directory(root, run_id)
    with run_lock(directory):
        return render_prepared_run(root, directory, choices)


def render_prepared_run(root, directory, choices):
    receipt = directory / "receipt.json"
    report = read_json(receipt)
    stage = report["stage"]
    recovering = (
        stage in {"render_preflight", "facefusion", "assembly", "verification"}
        and report.get("codex_choices") == choices
    )
    if stage == "complete" and report.get("codex_choices") == choices:
        return report
    if report["status"] != "awaiting_codex_selection" and not recovering:
        raise ValueError(f"Run is at {report['stage']} ({report['status']}); inspect its receipt")
    source = Path(report["source"])
    check_requirement(root, report["requirement"], report["simulation"])
    if file_sha256(source) != report["source_sha256"] or any(
        file_sha256(directory / name) != digest for name, digest in report["prepared_sha256"].items()
    ):
        raise ValueError("Source video or screening evidence changed after prepare")
    shots = read_json(directory / "shots.json")
    detected = read_json(directory / "tracks.json")
    plan = plan_render(detected["tracks"], report["screening"])
    assignments = codex_replacements(root, report, plan, choices)
    if recovering and "replacements" in report and any(
        report["replacements"].get(str(track_id), {}).get("sha256") != item["sha256"]
        for track_id, item in assignments.items()
    ):
        raise ValueError("Replacement portrait changed since rendering started")
    runtime, _ = prepare_demo_runtime(root)
    streams = read_json(directory / "input.json")["streams"]
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    audio_count = sum(stream["codec_type"] == "audio" for stream in streams)
    started = perf_counter()

    def advance(stage):
        nonlocal started
        previous = report["stage"]
        report["timing_seconds"][previous] = round(report["timing_seconds"].get(previous, 0) + perf_counter() - started, 2)
        report["stage"] = stage
        if stage == "complete":
            report["finished_at"] = datetime.now(UTC).isoformat()
        write_json(receipt, report)
        started = perf_counter()

    if not recovering:
        report.update(stage="render_preflight", codex_choices=choices,
                      selection_elapsed_seconds=max(0, round((
                          datetime.now(UTC) - datetime.fromisoformat(report["selection_started_at"])
                      ).total_seconds(), 2)))
    report["status"] = "in_progress"
    report.pop("error", None)
    try:
        previous_preview = Path(report["preview"]) if recovering and stage == "verification" else None
        if (previous_preview and previous_preview.is_file()
                and file_sha256(previous_preview) == report["preview_sha256"]):
            attempt = Path(mkdtemp(dir=directory, prefix="verification-"))
            comparison = attempt / "before-after.mp4"
            audio = ["-map", "0:a", "-c:a", "copy"] if audio_count else []
            make_comparison(runtime, source, previous_preview, comparison, video["avg_frame_rate"], audio)
            report.update(comparison=str(comparison), resumed_verification=True)
            verify_rendered(runtime, directory, source, report, shots, detected, plan, evidence_directory=attempt)
            advance("complete")
            return report
        attempt = Path(mkdtemp(dir=directory, prefix="render-")) if recovering else directory
        return render_preview(runtime, directory, source, report, shots, detected, plan, assignments, video, audio_count,
                              advance, attempt=attempt)
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as failure:
        report.update(status="failed", error=str(failure))
        write_json(receipt, report)
        raise ValueError(f"Render failed at {report['stage']}: {failure}; see {receipt}") from failure


def render_preview(runtime, directory, source, report, shots, detected, plan, assignments, video, audio_count, advance,
                   *, attempt=None):
    report.update(render_plan=plan, replacements=assignments)
    advance("facefusion")
    rendered = render_shots(runtime, directory, source, shots, plan, assignments)
    rendered_targets = {
        (anchor["track_id"], segment) for segment in rendered for anchor in plan[segment]
    }
    unrendered_targets = []
    for item in report["screening"]:
        if item["screening"] == "risk_detected":
            missing = [segment for segment in item["segments"] if (item["track_id"], segment) not in rendered_targets]
            if missing:
                unrendered_targets.append({"track_id": item["track_id"], "segments": missing})
    report["unrendered_targets"] = unrendered_targets
    advance("assembly")
    output, comparison = assemble(runtime, attempt or directory, source, shots["segments"], rendered, video, audio_count)
    if file_sha256(source) != report["source_sha256"] or any(
        file_sha256(Path(item["path"])) != item["sha256"] for item in assignments.values()
    ):
        raise ValueError("Source video or replacement image changed during preview")
    report.update(preview_created=True, quality_review_required=True, preview=str(output), comparison=str(comparison),
                  preview_sha256=file_sha256(output))
    advance("verification")
    verify_rendered(runtime, directory, source, report, shots, detected, plan, evidence_directory=attempt)
    advance("complete")
    return report


def verify_rendered(runtime, directory, source, report, shots, detected, plan, *, evidence_directory=None):
    evidence_directory = evidence_directory or directory
    output, comparison = Path(report["preview"]), Path(report["comparison"])
    report["verification"] = verify_streams(runtime, evidence_directory, {
        "original": source, "preview": output, "comparison": comparison,
    })
    checks = verify_face_selection(runtime, directory, output, shots, detected, plan, evidence_directory=evidence_directory)
    report["verification"]["pixel_checks"] = checks
    faces = [face for check in checks for face in check["faces"]]
    report["verification"]["pixel_checks_passed"] = any(face["target"] for face in faces) and all(
        face["pixel_delta_in_expected_range"] for face in faces
    )
    report["face_swap_rendered"] = report["verification"]["pixel_checks_passed"]
    if not report["face_swap_rendered"]:
        report["status"] = "preview_failed_verification"
    elif report["inconclusive_tracks"] or report["samples_without_detected_faces"] or report["unrendered_targets"]:
        report["status"] = "preview_needs_coverage_review"
    else:
        report.update(status="preview_needs_quality_review", output=str(output), output_is_source=False)


def review_preview(root, run_id, review):
    directory = preview_directory(root, run_id)
    receipt = read_json(directory / "receipt.json")
    if receipt["stage"] != "complete":
        raise ValueError("Review a completed run")
    decision = review.get("decision")
    notes = review.get("notes")
    if decision not in {"local_ready", "issues", "no_target_in_review"} or not isinstance(notes, str) or not notes.strip():
        raise ValueError("Record a review decision and observed evidence")
    coverage = review.get("coverage", {})
    if decision == "local_ready":
        if not receipt["face_swap_rendered"] or receipt["unrendered_targets"]:
            raise ValueError("Local-ready requires verified rendering for all confirmed targets")
        gaps = {
            "tracks": {str(item["track_id"]) for item in receipt["inconclusive_tracks"]},
            "frames": {str(item["frame"]) for item in receipt.get("samples_without_detected_faces", [])},
        }
        if not isinstance(coverage, dict) or coverage.keys() - gaps.keys():
            raise ValueError("Coverage must document track and frame findings")
        for key, expected in gaps.items():
            findings = coverage.get(key, {})
            if not isinstance(findings, dict) or findings.keys() != expected or any(
                not isinstance(finding, str) or not finding.strip() for finding in findings.values()
            ):
                raise ValueError(f"Local-ready requires evidence for each coverage gap in {key}")
    if decision == "no_target_in_review" and (
        not receipt.get("defer_render") or receipt["preview_created"] or any(
            track["screening"] != "no_high_match_reported" for track in receipt["screening"]
        )
    ):
        raise ValueError("No-target requires no PFR hit or unresolved track")
    check_requirement(root, receipt["requirement"], receipt["simulation"])
    if receipt.get("source_sha256") != file_sha256(Path(receipt["source"])):
        raise ValueError("Cannot review a changed source")
    if receipt.get("preview_sha256") and receipt["preview_sha256"] != file_sha256(Path(receipt["preview"])):
        raise ValueError("Cannot review a changed preview")
    path = directory / "codex-review.json"
    result = {"decision": decision, "notes": notes.strip()}
    if decision == "local_ready" and coverage:
        result["coverage"] = coverage
    if path.exists():
        previous = read_json(path)
        if any(previous.get(key) != result.get(key) for key in ("decision", "notes", "coverage")):
            raise ValueError("This run already has a Codex review")
        result = previous
    else:
        result.update(
            reviewed_at=datetime.now(UTC).isoformat(),
            source_sha256=receipt["source_sha256"],
            preview_sha256=receipt.get("preview_sha256"),
        )
        with path.open("x", encoding="utf-8") as target:
            json.dump(result, target, ensure_ascii=False, indent=2)
    if decision == "local_ready" and not receipt["simulation"]:
        result = result | export_final(root, run_id, receipt)
    return result


def export_final(root, run_id, receipt):
    parent = Path(root).resolve() / "outputs"
    directory = parent / run_id
    if directory.resolve() != directory:
        raise ValueError("Final output directory must be inside the project")
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / "final.mp4"
    expected_sha256 = receipt["preview_sha256"]
    if not output.exists():
        temporary = directory / f".final-{uuid4().hex}.tmp"
        try:
            shutil.copyfile(receipt["preview"], temporary)
            if file_sha256(temporary) != expected_sha256:
                raise ValueError("Rendered video changed during final export")
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)
    if output.resolve() != output or file_sha256(output) != expected_sha256:
        raise ValueError("The existing final video does not match the render receipt")
    manifest = {
        "requirement": receipt["requirement"], "run_id": run_id, "sha256": expected_sha256,
        "video": output.name, "submitted_to_requirement": False,
    }
    write_json(directory / "delivery.json", manifest)
    return {"final_video": str(output), "delivery_receipt": str(directory / "delivery.json")}
