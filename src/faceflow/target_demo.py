import base64
import json
import tempfile
from pathlib import Path
from time import perf_counter

from .pfr import associate_crops, check_images, pfr_endpoint
from .presets import resolve_preset
from .runtime import prepare_demo_runtime, render_demo
from .shots import extract_shots


def screen_candidates(endpoint, directory, candidates):
    batches = [candidates[offset:offset + 10] for offset in range(0, len(candidates), 10)]
    associated = []
    for number, batch in enumerate(batches, 1):
        receipt = check_images(endpoint, [{
            "client_id": candidate["client_id"],
            "image_base64": base64.b64encode((directory / candidate["crop"]).read_bytes()).decode("ascii"),
            "mime_type": "image/png",
        } for candidate in batch])
        name = "pfr-receipt.json" if len(batches) == 1 else f"pfr-receipt-{number:02d}.json"
        (directory / name).write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        associated.append(associate_crops(receipt, batch))
    profiles = {result["profile_id"] for result in associated}
    if len(profiles) != 1:
        raise ValueError("Expected a single PFR recognition profile across non-empty batches")
    locations = {
        "profile_id": profiles.pop(),
        "candidates": [candidate for result in associated for candidate in result["candidates"]],
        "disposition": "review_required",
    }
    (directory / "pfr-locations.json").write_text(json.dumps(locations, indent=2), encoding="utf-8")
    return len(batches)


def run_target_demo(root, live_pfr=False, preset_id="default"):
    runtime, fixtures = prepare_demo_runtime(root)
    replacement, replacement_info = resolve_preset(runtime.root, preset_id)
    parent = runtime.root / "runs/demo/media"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="SIM-TARGETS-", dir=parent))
    target = directory / "input.mp4"
    bystander = fixtures / "synthetic_default.png"
    runtime.run([
        runtime.bin / "ffmpeg.exe", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-framerate", "12", "-t", "1.25", "-i", fixtures / "synthetic_actor.png",
        "-loop", "1", "-framerate", "12", "-t", "1.25", "-i", bystander,
        "-filter_complex",
        "[0:v]scale=384:384,split[a][b];[1:v]scale=384:384,split[c][d];"
        "[a][c]hstack,trim=end_frame=9[first];[d][b]hstack[second];"
        "[first][second]concat=n=2:v=1:a=0[video]",
        "-map", "[video]", "-r", "12", "-c:v", "libx264", "-pix_fmt", "yuv420p", target,
    ], directory / "fixture.log", 60)

    started = perf_counter()
    shots = extract_shots(runtime, target, directory)
    timings = {"sampling": round(perf_counter() - started, 3)}
    if shots["frame_count"] != 24 or [segment["start_frame"] for segment in shots["segments"]] != [0, 9]:
        raise ValueError(f"Scene detection did not find the fixture cut; see {directory / 'shots.json'}")

    worker = Path(__file__).with_name("target_worker.py")
    command = [runtime.python, "-X", "utf8", "-B", "-s", worker, runtime.engine, directory]
    started = perf_counter()
    runtime.run([*command, "detect"], directory / "detect.log", 120)
    timings["face_crops"] = round(perf_counter() - started, 3)
    candidates = json.loads((directory / "candidates.json").read_text(encoding="utf-8"))
    anchor = candidates[0]
    batch_count = 0
    if live_pfr:
        started = perf_counter()
        batch_count = screen_candidates(pfr_endpoint(runtime.root), directory, candidates)
        timings["pfr"] = round(perf_counter() - started, 3)

    started = perf_counter()
    output = render_demo(runtime, directory, target, replacement, [
        "--face-selector-mode", "reference", "--face-selector-order", "left-right",
        "--reference-frame-number", str(anchor["frame"]),
        "--reference-face-position", str(anchor["position"]),
        "--reference-face-distance", "0.2",
    ])
    timings["render"] = round(perf_counter() - started, 3)
    runtime.run([*command, "verify"], directory / "verify.log", 120)
    comparison = directory / "before-after.mp4"
    runtime.run([
        runtime.bin / "ffmpeg.exe", "-hide_banner", "-loglevel", "error",
        "-i", target, "-i", output, "-filter_complex", "[0:v][1:v]hstack=shortest=1[comparison]",
        "-map", "[comparison]", "-c:v", "libx264", "-pix_fmt", "yuv420p", comparison,
    ], directory / "comparison.log", 60)
    verification = json.loads((directory / "selection-check.json").read_text(encoding="utf-8"))
    result = {
        "simulation": True, "pfr_called": live_pfr,
        "selection_basis": "synthetic_fixture_known_target",
        "replacement": replacement_info,
        "sample_count": len(shots["segments"]), "crop_count": len(candidates),
        "pfr_batches": batch_count, "timing_seconds": timings,
        "reference": anchor, "selection_check": verification,
        "real_publication": False, "directory": str(directory), "comparison": str(comparison),
    }
    (directory / "receipt.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
