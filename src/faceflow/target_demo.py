import json
import tempfile
from pathlib import Path
from time import perf_counter

from .pfr import PfrClient, pfr_endpoint, screen_candidates
from .presets import DEFAULT_PRESET_ID, DEMO_ACTOR_ID, DEMO_BYSTANDER_ID, resolve_preset
from .preview import run_preview
from .runtime import prepare_demo_runtime, render_demo
from .shots import extract_shots


def create_preview_fixture(runtime, directory):
    source = directory / "synthetic-video.mp4"
    actor, _ = resolve_preset(runtime.root, DEMO_ACTOR_ID)
    bystander, _ = resolve_preset(runtime.root, DEMO_BYSTANDER_ID)
    runtime.run([
        runtime.bin / "ffmpeg.exe", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-framerate", "12", "-t", "1", "-i", actor,
        "-loop", "1", "-framerate", "12", "-t", "1", "-i", bystander,
        "-f", "lavfi", "-t", "2", "-i", "sine=frequency=440:sample_rate=44100",
        "-filter_complex",
        "[0:v]scale=288:288,split[a][b];[1:v]scale=288:288,split[c][d];"
        "[a][c]hstack,pad=768:384:96:48:black[first];[d][b]hstack,pad=768:384:96:48:white[second];"
        "[first][second]concat=n=2:v=1:a=0[video]",
        "-map", "[video]", "-map", "2:a:0", "-r", "12", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", "-c:a", "aac", source,
    ], directory / "fixture.log", 60)
    return source


def run_preview_demo(root, track_presets=None, *, defer_render=False):
    runtime, _ = prepare_demo_runtime(root)
    parent = runtime.root / "runs/demo/media"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="SIM-PREVIEW-", dir=parent))
    source = create_preview_fixture(runtime, directory)

    def screen(check, batch_directory, candidates, *, crop_directory):
        def synthetic_hits(images):
            return {"structuredContent": {"recognition_profile_id": "simulation-only", "items": [
                {
                    "index": index, "client_id": image["client_id"], "status": "SUCCEEDED",
                    "is_public_figure": True, "reason": "HIGH_CONFIDENCE_MATCH",
                } for index, image in enumerate(images)
            ]}}

        return screen_candidates(synthetic_hits, batch_directory, candidates, crop_directory=crop_directory)

    return run_preview(
        root, source, simulated_screen=screen, defer_render=defer_render,
        track_presets={1: "portrait-01", 2: "portrait-02"} | (track_presets or {}),
    )


def run_target_demo(root, live_pfr=False, preset_id=DEFAULT_PRESET_ID):
    runtime, _ = prepare_demo_runtime(root)
    replacement, replacement_info = resolve_preset(runtime.root, preset_id)
    parent = runtime.root / "runs/demo/media"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="SIM-TARGETS-", dir=parent))
    target = directory / "input.mp4"
    actor, _ = resolve_preset(runtime.root, DEMO_ACTOR_ID)
    bystander, _ = resolve_preset(runtime.root, DEMO_BYSTANDER_ID)
    runtime.run([
        runtime.bin / "ffmpeg.exe", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-framerate", "12", "-t", "1.25", "-i", actor,
        "-loop", "1", "-framerate", "12", "-t", "1.25", "-i", bystander,
        "-filter_complex",
        "[0:v]scale=288:288,split[a][b];[1:v]scale=288:288,split[c][d];"
        "[a][c]hstack,pad=768:384:96:48:black,trim=end_frame=9[first];"
        "[d][b]hstack,pad=768:384:96:48:white[second];"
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
        client = PfrClient(pfr_endpoint(runtime.root))
        _, batch_count = screen_candidates(client.check_images, directory, candidates)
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
