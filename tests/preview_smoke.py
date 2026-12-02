import json
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from faceflow.preview import file_sha256, run_preview
from faceflow.presets import resolve_preset
from faceflow.runtime import prepare_demo_runtime
from faceflow.target_demo import screen_candidates


runtime, fixtures = prepare_demo_runtime(ROOT)
replacement, replacement_info = resolve_preset(ROOT, "portrait-01")
directory = ROOT / "runs" / "demo" / f"PREVIEW-SMOKE-{uuid4().hex[:8]}"
directory.mkdir(parents=True)
source = directory / "synthetic-video.mp4"
runtime.run([
    runtime.bin / "ffmpeg.exe", "-nostdin", "-hide_banner", "-loglevel", "error",
    "-loop", "1", "-framerate", "12", "-t", "1", "-i", fixtures / "synthetic_actor.png",
    "-loop", "1", "-framerate", "12", "-t", "1", "-i", fixtures / "synthetic_default.png",
    "-f", "lavfi", "-t", "2", "-i", "sine=frequency=440:sample_rate=44100",
    "-filter_complex",
    "[0:v]scale=384:384,split[a][b];[1:v]scale=384:384,split[c][d];"
    "[a][c]hstack[first];[d][b]hstack[second];[first][second]concat=n=2:v=1:a=0[video]",
    "-map", "[video]", "-map", "2:a:0", "-r", "12", "-c:v", "libx264",
    "-pix_fmt", "yuv420p", "-c:a", "aac", source,
], directory / "fixture.log", 60)


def fixture_screen(mode):
    def screen(endpoint, batch_directory, candidates):
        if mode == "offline":
            raise OSError("synthetic service failure")
        items = []
        for index, candidate in enumerate(candidates):
            hit = mode == "mixed" and candidate["track_id"] == 1
            reason = "HIGH_CONFIDENCE_MATCH" if hit else "NO_MATCH"
            if mode == "uncertain" or (mode == "mixed" and not hit):
                reason = "NO_FACE"
            items.append({
                "index": index, "client_id": candidate["client_id"], "status": "SUCCEEDED",
                "is_public_figure": hit, "reason": reason, "error": None,
            })
        receipt = {"structuredContent": {"recognition_profile_id": "simulation-only", "items": items}}
        with patch("faceflow.target_demo.check_images", return_value=receipt):
            return screen_candidates(endpoint, batch_directory, candidates)

    return screen


results = {}
requirement = {"id": "SIM-PREVIEW", "revision": "2026-12-02T00:00:00Z"}
for mode, expected_status in (
    ("mixed", "preview_needs_coverage_review"), ("negative", "no_match_no_render"), ("uncertain", "review_required"),
):
    report = run_preview(ROOT, source, replacement, requirement=requirement, simulated_screen=fixture_screen(mode))
    assert report["status"] == expected_status, report
    assert report["simulation"] and report["screening_source"] == "fixture"
    assert report["requirement"] == requirement
    preview_dir = Path(report["directory"])
    assert preview_dir.parent == ROOT / "runs/demo"
    shots = json.loads((preview_dir / "shots.json").read_text(encoding="utf-8"))
    sample_images = {sample["frame"]: sample["image"] for sample in shots["samples"]}
    assert len(shots["segments"]) == 2 and len(shots["samples"]) > 2
    assert all(segment["image"] == sample_images[segment["frame"]] for segment in shots["segments"])
    results[mode] = {key: report[key] for key in (
        "directory", "status", "pfr_images", "preview_created", "review_required", "inconclusive_tracks",
    )}
    if mode == "mixed":
        assert Path(report["replacement"]) == replacement
        assert report["replacement_sha256"] == replacement_info["sha256"]
        assert report["preview_sha256"] == file_sha256(Path(report["preview"]))
        assert report["preview_created"] and report["review_required"] and len(report["inconclusive_tracks"]) == 1
        results[mode]["comparison"] = report["comparison"]
        plan = report["render_plan"]
        assert len(plan) == 2 and [anchors[0]["position"] for anchors in plan.values()] == [0, 1], plan
        assert report["verification"]["video"]["nb_frames"] == "24"
        assert len(report["verification"]["audio_hashes"]) == 1
        assert all(
            len(check["faces"]) == 2 and all(face["passed"] for face in check["faces"])
            for check in report["verification"]["face_checks"]
        )
        results[mode]["report_verification"] = report["verification"]
    else:
        assert "preview" not in report

for stage, mode in (("pfr", "offline"), ("facefusion", "mixed")):
    with patch("faceflow.preview.render_shots", side_effect=ValueError("synthetic render failure")):
        try:
            run_preview(ROOT, source, simulated_screen=fixture_screen(mode))
        except ValueError as failure:
            evidence = Path(str(failure).split("; see ", 1)[1])
            failed = json.loads(evidence.read_text(encoding="utf-8"))
            assert failed["status"] == "failed" and failed["stage"] == stage and failed["simulation"]
            assert failed["screening_source"] == "fixture" and not failed["preview_created"]
            assert not list(evidence.parent.glob("shot-*-pass-*"))
            results[stage] = {"status": failed["status"], "stage": failed["stage"], "receipt": str(evidence)}
        else:
            raise AssertionError(f"Failure was not recorded at {stage}")

output = {"simulation": True, "fixture": str(source), "replacement": replacement_info, "results": results}
(directory / "results.json").write_text(json.dumps(output, indent=2), encoding="utf-8")
print(json.dumps(output, indent=2))
