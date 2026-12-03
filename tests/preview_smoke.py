import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from faceflow.pfr import screen_candidates
from faceflow.preview import file_sha256, read_json, render_prepared, review_preview, run_preview
from faceflow.presets import DEFAULT_PRESET_ID, DEMO_ACTOR_ID, DEMO_BYSTANDER_ID, resolve_preset
from faceflow.runtime import prepare_demo_runtime
from faceflow.target_demo import create_preview_fixture, run_preview_demo


runtime, fixtures = prepare_demo_runtime(ROOT)
replacement, replacement_info = resolve_preset(ROOT, "portrait-01")
directory = ROOT / "runs" / "demo" / f"PREVIEW-SMOKE-{uuid4().hex[:8]}"
directory.mkdir(parents=True)
source = create_preview_fixture(runtime, directory)


def fixture_screen(mode):
    def screen(check, batch_directory, candidates, *, crop_directory):
        if mode == "offline":
            raise OSError("synthetic service failure")
        items = []
        for index, candidate in enumerate(candidates):
            hit = candidate["track_id"] == 1 and (
                mode == "partial" or (mode == "mixed" and batch_directory.name != "pfr-round-1")
            )
            reason = "HIGH_CONFIDENCE_MATCH" if hit else "NO_MATCH"
            if mode == "uncertain" or (mode == "mixed" and candidate["track_id"] != 1):
                reason = "NO_FACE"
            items.append({
                "index": index, "client_id": candidate["client_id"], "status": "SUCCEEDED",
                "is_public_figure": hit, "reason": reason, "error": None,
            })
        receipt = {"structuredContent": {"recognition_profile_id": "simulation-only", "items": items}}
        return screen_candidates(lambda images: receipt, batch_directory, candidates, crop_directory=crop_directory)

    return screen


results = {}
for mode, expected_status in (
    ("mixed", "preview_needs_coverage_review"), ("negative", "no_match_in_samples"), ("uncertain", "review_required"),
):
    report = run_preview(ROOT, source, replacement, simulated_screen=fixture_screen(mode))
    assert report["status"] == expected_status, report
    assert report["simulation"] and report["screening_source"] == "fixture"
    assert report["requirement"] is None
    assert report["coverage_scope"] == "sampled_frames" and report["review_required"]
    preview_dir = Path(report["directory"])
    assert preview_dir.parent == ROOT / "runs/demo"
    shots = json.loads((preview_dir / "shots.json").read_text(encoding="utf-8"))
    sample_images = {sample["frame"]: sample["image"] for sample in shots["samples"]}
    assert len(shots["segments"]) == 2 and len(shots["samples"]) > 2
    assert all(segment["image"] == sample_images[segment["frame"]] for segment in shots["segments"])
    results[mode] = {key: report[key] for key in (
        "directory", "status", "pfr_images", "preview_created", "review_required", "coverage_scope", "inconclusive_tracks",
    )}
    if mode == "mixed":
        assert report["face_swap_rendered"]
        assert Path(report["replacements"][1]["path"]) == replacement
        assert report["replacements"][1]["sha256"] == replacement_info["sha256"]
        assert report["preview_sha256"] == file_sha256(Path(report["preview"]))
        assert report["preview_created"] and report["quality_review_required"] and len(report["inconclusive_tracks"]) == 1
        assert report["unrendered_targets"] == []
        assert [item["pfr_reason"] for item in report["screening"][0]["evidence"]] == [
            "NO_MATCH", "HIGH_CONFIDENCE_MATCH",
        ]
        results[mode]["comparison"] = report["comparison"]
        plan = report["render_plan"]
        assert len(plan) == 2 and [plan[segment][0]["position"] for segment in (1, 2)] == [0, 1], plan
        assert report["verification"]["video"]["nb_frames"] == "24"
        assert len(report["verification"]["audio_hashes"]) == 1
        assert report["verification"]["pixel_checks_passed"]
        assert all(len(check["faces"]) == 2 for check in report["verification"]["pixel_checks"])
        results[mode]["report_verification"] = report["verification"]
    else:
        assert "preview" not in report and not report["face_swap_rendered"]
        if mode == "negative":
            assert report["output_is_source"] and Path(report["output"]) == source
        else:
            assert "output" not in report


multi = run_preview_demo(ROOT, track_presets={1: "portrait-01", 2: "portrait-02"})
assert multi["status"] == "preview_needs_quality_review", multi
assert multi["pfr_images"] == 2 and multi["pfr_batches"] == 1
assert {track: value["preset_id"] for track, value in multi["replacements"].items()} == {
    1: "portrait-01", 2: "portrait-02",
}
assert multi["verification"]["pixel_checks_passed"], multi["verification"]
assert all(len(check["faces"]) == 2 and all(face["target"] for face in check["faces"])
           for check in multi["verification"]["pixel_checks"])
assert multi["verification"]["video"]["nb_frames"] == "24" and len(multi["verification"]["audio_hashes"]) == 1
assert len(list(Path(multi["directory"]).glob("shot-*/output.mp4"))) == 2
results["multiple_targets"] = {key: multi[key] for key in (
    "directory", "status", "pfr_images", "pfr_batches", "comparison", "timing_seconds", "replacements",
)}


def mocked_pfr(images):
    return {"structuredContent": {"recognition_profile_id": "mocked-live-path", "items": [
        {"index": index, "client_id": image["client_id"], "status": "SUCCEEDED",
         "reason": "HIGH_CONFIDENCE_MATCH", "is_public_figure": True}
        for index, image in enumerate(images)
    ]}}


def mocked_pfr_one_target(images):
    response = mocked_pfr(images)
    for item in response["structuredContent"]["items"]:
        _, frame, _, position = item["client_id"].split("-")
        target_position = 0 if int(frame) < 12 else 1
        if int(position) != target_position:
            item.update(reason="NO_MATCH", is_public_figure=False)
    return response


with (
    TemporaryDirectory() as isolated_root,
    patch("faceflow.preview.prepare_demo_runtime", return_value=(runtime, fixtures)),
    patch("faceflow.preview.resolve_preset", side_effect=lambda root, preset_id: resolve_preset(ROOT, preset_id)),
    patch("faceflow.preview.pfr_endpoint", return_value="fixture"),
    patch("faceflow.preview.PfrClient") as client,
):
    client.return_value.check_images.side_effect = mocked_pfr
    with patch("faceflow.preview.render_shots") as render:
        live_path = run_preview(isolated_root, source)
        client.return_value.check_images.assert_called_once()
        render.assert_not_called()
    client.return_value.check_images.side_effect = mocked_pfr_one_target
    approved = run_preview(isolated_root, source, render_local=True)
    assert not approved["simulation"] and approved["screening_source"] == "live_pfr"
    assert approved["face_swap_rendered"] and not approved["output_is_source"], approved
    assert approved["source_sha256"] == file_sha256(source)
    assert approved["replacements"][1]["preset_id"] == DEFAULT_PRESET_ID and len(approved["replacements"]) == 1
    assert approved["verification"]["video"]["nb_frames"] == "24" and len(approved["verification"]["audio_hashes"]) == 1
    assert all(sum(face["target"] for face in check["faces"]) == 1
               for check in approved["verification"]["pixel_checks"])
    assert Path(approved["comparison"]).is_file()
    prepared = run_preview(isolated_root, source, defer_render=True)
    assert prepared["status"] == "awaiting_codex_selection", prepared
    run_path = Path(prepared["directory"])
    run_id = run_path.name
    choices = {"run_id": run_id, "tracks": [
        {"track_id": target["track_id"], "preset_id": "portrait-01", "reason": "Fixture portrait"}
        for target in prepared["targets"]
    ]}
    with patch("faceflow.preview.verify_rendered", side_effect=ValueError("synthetic verification interruption")):
        try:
            render_prepared(isolated_root, run_id, choices)
        except ValueError as failure:
            assert "synthetic verification interruption" in str(failure)
        else:
            raise AssertionError("Expected interrupted verification")
    first_attempt = read_json(run_path / "receipt.json")
    assert first_attempt["status"] == "failed" and first_attempt["stage"] == "verification"
    client.return_value.check_images.reset_mock()
    with patch("faceflow.preview.render_shots", side_effect=AssertionError("Rerendering verified clips")):
        resumed = render_prepared(isolated_root, run_id, choices)
    client.return_value.check_images.assert_not_called()
    assert resumed["status"] == "preview_needs_quality_review" and resumed["resumed_verification"], resumed
    assert first_attempt["preview_sha256"] == resumed["preview_sha256"]
    finished = review_preview(isolated_root, run_id, {"decision": "local_ready", "notes": "Fixture review"})
    assert file_sha256(Path(finished["final_video"])) == resumed["preview_sha256"]
    results["verification_resume"] = {"status": resumed["status"], "transport": "mocked", "final_export": True}
assert live_path["status"] == "review_required" and not live_path["preview_created"]
assert "preview" not in live_path and "render_plan" not in live_path
results["live_path_guard"] = {"status": live_path["status"], "transport": "mocked"}
results["swap_entry"] = {"status": approved["status"], "transport": "mocked",
                         "face_swap_rendered": approved["face_swap_rendered"]}


def with_overlapping_face(path):
    document = read_json(path)
    if path.name == "tracks.json":
        for observation in document["tracks"][0]["observations"]:
            if observation["segment"] == 2:
                observation.pop("crop")
                observation["issue"] = "overlapping_faces"
    return document


with patch("faceflow.preview.read_json", side_effect=with_overlapping_face):
    partial = run_preview(ROOT, source, replacement, simulated_screen=fixture_screen("partial"))
assert partial["status"] == "preview_needs_coverage_review" and partial["quality_review_required"]
assert partial["inconclusive_tracks"] == [] and partial["samples_without_detected_faces"] == []
assert partial["unrendered_targets"] == [{"track_id": 1, "segments": [2]}]
assert partial["pfr_images"] == 3
results["partial"] = {key: partial[key] for key in ("directory", "status", "unrendered_targets")}

cameo = directory / "short-cameo.mp4"
runtime.run([
    runtime.bin / "ffmpeg.exe", "-hide_banner", "-loglevel", "error",
    "-loop", "1", "-framerate", "12", "-i", resolve_preset(ROOT, DEMO_ACTOR_ID)[0],
    "-loop", "1", "-framerate", "12", "-i", resolve_preset(ROOT, DEMO_BYSTANDER_ID)[0],
    "-filter_complex",
    "[0:v]scale=384:384,pad=768:384:0:0:gray[base];[1:v]scale=192:192[face];"
    "[base][face]overlay=480:96:enable='between(t,3.5,4.0)'[out]",
    "-map", "[out]", "-t", "10", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", cameo,
], directory / "cameo-fixture.log", 60)
cameo_report = run_preview(ROOT, cameo, simulated_screen=fixture_screen("negative"))
assert cameo_report["shot_count"] == 1 and cameo_report["pfr_images"] == 3
assert cameo_report["sampled_frames"] == 5 and cameo_report["status"] == "review_required"
assert cameo_report["inconclusive_tracks"] == [{"track_id": 2, "segments": [1]}]
assert cameo_report["review_required"] and cameo_report["coverage_scope"] == "sampled_frames"
results["short_cameo"] = {key: cameo_report[key] for key in (
    "directory", "status", "coverage_scope", "shot_count", "sampled_frames", "pfr_images",
)}

for stage, mode in (("pfr", "offline"), ("facefusion", "mixed")):
    with patch("faceflow.preview.render_shots", side_effect=ValueError("synthetic render failure")):
        try:
            run_preview(ROOT, source, simulated_screen=fixture_screen(mode))
        except ValueError as failure:
            evidence = Path(str(failure).split("; see ", 1)[1])
            failed = json.loads(evidence.read_text(encoding="utf-8"))
            assert failed["status"] == "failed" and failed["stage"] == stage and failed["simulation"]
            assert failed["screening_source"] == "fixture" and not failed["preview_created"]
            assert not list(evidence.parent.glob("shot-*"))
            results[stage] = {"status": failed["status"], "stage": failed["stage"], "receipt": str(evidence)}
        else:
            raise AssertionError(f"Failure was not recorded at {stage}")

output = {"simulation": True, "fixture": str(source), "replacement": replacement_info, "results": results}
(directory / "results.json").write_text(json.dumps(output, indent=2), encoding="utf-8")
print(json.dumps(output, indent=2))
