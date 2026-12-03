import hashlib
import json
import sys
import tempfile
import unittest
from email.message import Message
from io import BytesIO
from itertools import product
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from faceflow.engine import run_demo
from faceflow.ledger import Ledger
from faceflow.pfr import PfrClient, associate_crops, evaluate_screening, screen_candidates
from faceflow.presets import FILTER_CHOICES, list_presets, resolve_preset
from faceflow.preview import assemble, assign_replacements, codex_replacements, ffmpeg, file_sha256, plan_render, probe
from faceflow.preview import review_preview, run_lock, run_preview, screen_tracks, write_json
from faceflow.runtime import LocalRuntime
from faceflow.shots import extract_shots, plan_shots, supplement_samples


class PresetTests(unittest.TestCase):
    def test_catalog_resolves_distinct_images_and_keeps_default(self):
        root = Path(__file__).resolve().parents[1]
        presets = list_presets(root)
        ids = [preset["id"] for preset in presets]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(resolve_preset(root)[0], root / "fixtures/demo/presets/portrait-01.png")
        used_digests = set()
        for preset_id in ids:
            with self.subTest(preset=preset_id):
                image, evidence = resolve_preset(root, preset_id)
                digest = hashlib.sha256(image.read_bytes()).hexdigest()
                self.assertEqual(evidence["preset_id"], preset_id)
                self.assertEqual(evidence["sha256"], digest)
                self.assertEqual(root / evidence["image"], image)
                self.assertNotIn(digest, used_digests)
                used_digests.add(digest)

    def test_unknown_preset_fails_explicitly(self):
        root = Path(__file__).resolve().parents[1]
        with self.assertRaisesRegex(ValueError, "Unknown replacement preset"):
            resolve_preset(root, "unknown")

    def test_every_base_combination_has_a_preset_and_supports_shape_filtering(self):
        root = Path(__file__).resolve().parents[1]
        fields = ("presentation", "age", "look")
        presets = list_presets(root)
        combinations = {tuple(preset[field] for field in fields) for preset in presets}
        self.assertEqual(combinations, set(product(*(FILTER_CHOICES[field] for field in fields))))
        self.assertEqual({preset["face_shape"] for preset in presets}, set(FILTER_CHOICES["face_shape"]))
        matches = list_presets(root, age="middle", look="deep", face_shape="round")
        self.assertIn("portrait-23", [preset["id"] for preset in matches])
        self.assertTrue(all(
            (preset["age"], preset["look"], preset["face_shape"]) == ("middle", "deep", "round")
            for preset in matches
        ))


class ShotTests(unittest.TestCase):
    def test_uneven_shots_get_one_interior_sample_each(self):
        scores = [0, 0, 0, 24, 0, 0, 0, 0, 0, 0]
        metadata = "".join(
            f"frame:{index} pts:{index} pts_time:{index / 4}\nlavfi.scd.score={score}\n"
            for index, score in enumerate(scores)
        )
        segments = plan_shots(metadata)["segments"]
        self.assertEqual(
            [(segment["start_frame"], segment["last_frame"], segment["frame"]) for segment in segments],
            [(0, 2, 1), (3, 9, 6)],
        )
        self.assertEqual(segments[1]["start_reasons"], ["scene_cut"])
        self.assertEqual(segments[1]["seconds"], 1.5)

    def test_continuous_shot_can_be_split_at_reviewed_person_change(self):
        metadata = "".join(
            f"frame:{index} pts:{index} pts_time:{index / 4}\nlavfi.scd.score=0\n"
            for index in range(8)
        )
        self.assertEqual(len(plan_shots(metadata)["segments"]), 1)
        segments = plan_shots(metadata, (0.7,))["segments"]
        self.assertEqual([segment["start_frame"] for segment in segments], [0, 3])
        self.assertEqual(segments[1]["start_reasons"], ["person_change"])
        with self.assertRaisesRegex(ValueError, "within the video"):
            plan_shots(metadata, (2.0,))

    def test_two_frame_preview_keeps_both_frames(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)

            def run(command, log, timeout):
                if log.name == "scene-timeline.log":
                    log.write_text("frame:0 pts:0 pts_time:0\nlavfi.scd.score=0\n"
                                   "frame:1 pts:1 pts_time:0.04\nlavfi.scd.score=0\n", encoding="utf-8")
                else:
                    for number in range(1, command[command.index("-frames:v") + 1] + 1):
                        (directory / f"sample-{number:06d}.png").touch()

            runtime = Mock(bin=directory, run=run)
            shots = extract_shots(runtime, directory / "input.mp4", directory, sample_interval=2.5)
            self.assertEqual([sample["frame"] for sample in shots["samples"]], [0, 1])
            self.assertEqual(shots["segments"][0]["image"], shots["samples"][0]["image"])


class LedgerTests(unittest.TestCase):
    def test_dedup_and_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            with Ledger(Path(directory) / "ledger.sqlite3") as ledger:
                item = {"id": "example", "code": "example", "updatedAt": "2026-12-01T00:00:00Z"}
                payload = {"view": "summary", "items": [item]}
                self.assertEqual(ledger.ingest(payload)["counts"]["new"], 1)
                self.assertEqual(ledger.ingest(payload)["counts"]["unchanged"], 1)
                assessment = {
                    "requirement_id": "example", "revision": item["updatedAt"],
                    "evidence_version": ledger.report()["items"][0]["evidence_version"],
                    "route": "clarify", "reason": "Need source",
                }
                self.assertEqual(ledger.assess(assessment)["state"], "review_required")
                count = ledger.report()["event_count"]
                ledger.assess(assessment)
                self.assertEqual(ledger.report()["event_count"], count)
                revised = {**item, "updatedAt": "2026-12-02T00:00:00Z"}
                self.assertEqual(ledger.ingest({"view": "summary", "items": [revised]})["counts"]["updated"], 1)
                self.assertEqual(ledger.ingest(payload)["counts"]["stale"], 1)
                self.assertIsNone(ledger.report()["items"][0]["assessment"])
                with self.assertRaises(ValueError):
                    ledger.assess(assessment)

    def test_invalid_query_not_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            with Ledger(Path(directory) / "ledger.sqlite3") as ledger:
                with self.assertRaises(ValueError):
                    ledger.ingest({"view": "summary", "error": "unavailable"})

    def test_new_brief_evidence_invalidates_old_assessment(self):
        with tempfile.TemporaryDirectory() as directory:
            with Ledger(Path(directory) / "ledger.sqlite3") as ledger:
                item = {"id": "example", "code": "example", "updatedAt": "2026-12-01T00:00:00Z"}
                ledger.ingest({"view": "summary", "items": [{**item, "title": "Keep this title"}]})
                assessment = {
                    "requirement_id": "example", "revision": item["updatedAt"],
                    "evidence_version": ledger.report()["items"][0]["evidence_version"],
                    "route": "clarify", "reason": "Summary only",
                }
                ledger.assess(assessment)
                brief = {"view": "blind_brief", "items": [{**item, "description": "New context"}]}
                self.assertEqual(ledger.ingest(brief)["counts"]["evidence_added"], 1)
                self.assertEqual(ledger.ingest(brief)["counts"]["unchanged"], 1)
                row = ledger.report()["items"][0]
                self.assertEqual(row["state"], "discovered")
                self.assertIsNone(row["assessment"])
                self.assertEqual(row["summary"], {"title": "Keep this title", "description": "New context"})
                with self.assertRaisesRegex(ValueError, "stale evidence_version"):
                    ledger.assess(assessment)
                assessment["evidence_version"] = row["evidence_version"]
                self.assertEqual(ledger.assess(assessment)["state"], "review_required")

    def test_null_summary_keeps_brief_but_null_brief_clears_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            with Ledger(Path(temporary) / "ledger.sqlite3") as ledger:
                item = {"id": "example", "code": "example", "updatedAt": "2026-12-01T00:00:00Z"}
                ledger.ingest({"view": "blind_brief", "items": [{**item, "description": "Full brief"}]})
                before = ledger.report()
                for blank in (None, "", "  "):
                    with self.subTest(blank=blank):
                        summary = {"view": "summary", "items": [{**item, "description": blank}]}
                        self.assertEqual(ledger.ingest(summary)["counts"]["unchanged"], 1)
                        self.assertEqual(ledger.report(), before)
                cleared = [{**item, "description": None}]
                self.assertEqual(ledger.ingest({"view": "blind_brief", "items": cleared})["counts"]["evidence_added"], 1)
                self.assertIsNone(ledger.report()["items"][0]["summary"]["description"])


class ScreeningTests(unittest.TestCase):
    def test_screening_never_approves(self):
        cases = [
            ("HIGH_CONFIDENCE_MATCH", True, "SUCCEEDED", "risk_detected"),
            ("NO_MATCH", False, "SUCCEEDED", "no_high_match_reported"),
            ("LOW_CONFIDENCE_ONLY", False, "SUCCEEDED", "inconclusive"),
            ("NO_FACE", False, "SUCCEEDED", "inconclusive"),
            ("INSUFFICIENT_QUALITY", False, "SUCCEEDED", "inconclusive"),
            (None, None, "FAILED", "inconclusive"),
            ("NO_MATCH", True, "FAILED", "inconclusive"),
            ("NO_MATCH", True, "SUCCEEDED", "inconclusive"),
            ("HIGH_CONFIDENCE_MATCH", True, "FAILED", "inconclusive"),
        ]
        for reason, flag, status, expected in cases:
            with self.subTest(reason=reason):
                result = evaluate_screening({
                    "recognition_profile_id": "test",
                    "items": [{"index": 0, "status": status, "is_public_figure": flag, "reason": reason}],
                })
                self.assertEqual(result["screening"], expected)
                self.assertFalse(result["production_allowed"])
                self.assertFalse(result["authorization_verified"])

    def test_missing_profile_and_items(self):
        self.assertEqual(evaluate_screening({})["screening"], "inconclusive")
        item = {"index": 0, "is_public_figure": True, "reason": "HIGH_CONFIDENCE_MATCH", "status": "SUCCEEDED"}
        self.assertEqual(evaluate_screening({"items": [item]})["screening"], "inconclusive")

    def test_inconsistent_hit_is_inconclusive_in_both_paths(self):
        item = {"index": 0, "client_id": "face", "is_public_figure": True, "reason": "NO_MATCH",
                "status": "SUCCEEDED"}
        receipt = {"structuredContent": {"recognition_profile_id": "fixture", "items": [item]}}
        assessment = evaluate_screening(receipt)
        crop = associate_crops(receipt, [{"client_id": "face"}])["candidates"][0]
        self.assertEqual(crop["screening"], "inconclusive")
        self.assertEqual(assessment["screening"], crop["screening"])

    def test_crop_hit_maps_to_face_in_same_frame(self):
        candidates = [
            {"client_id": "left", "frame": 12, "position": 0},
            {"client_id": "right", "frame": 12, "position": 1},
        ]
        receipt = {"structuredContent": {"recognition_profile_id": "fixture", "items": [
            {"index": 0, "client_id": "left", "status": "SUCCEEDED",
             "is_public_figure": False, "reason": "NO_MATCH"},
            {"index": 1, "client_id": "right", "status": "SUCCEEDED",
             "is_public_figure": True, "reason": "HIGH_CONFIDENCE_MATCH"},
        ]}}
        result = associate_crops(receipt, candidates)
        self.assertEqual(result["candidates"][0]["screening"], "no_high_match_reported")
        self.assertEqual(result["candidates"][1]["screening"], "risk_detected")
        self.assertEqual(result["candidates"][1]["position"], 1)
        self.assertEqual(result["disposition"], "review_required")
        receipt["structuredContent"]["items"][1]["client_id"] = "left"
        with self.assertRaisesRegex(ValueError, "ID and index"):
            associate_crops(receipt, candidates)

    def test_crop_batches_preserve_identity_after_index_restarts(self):
        def screen(images):
            return {"structuredContent": {"recognition_profile_id": "fixture", "items": [
                {"index": index, "client_id": image["client_id"], "status": "SUCCEEDED",
                 "is_public_figure": False, "reason": "NO_MATCH"}
                for index, image in enumerate(images)
            ]}}

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "crop.png").write_bytes(b"mock image")
            candidates = [{"client_id": f"face-{index}", "crop": "crop.png"} for index in range(11)]
            check = Mock(side_effect=screen)
            locations, count = screen_candidates(check, directory, candidates)
            self.assertEqual(count, 2)
            self.assertEqual([len(call.args[0]) for call in check.call_args_list], [10, 1])
            self.assertTrue((directory / "pfr-receipt-02.json").is_file())
        self.assertEqual(
            [candidate["client_id"] for candidate in locations["candidates"]],
            [candidate["client_id"] for candidate in candidates],
        )

    def test_mcp_reuses_initialization_headers_and_request_ids(self):
        calls = []

        def send(request, timeout):
            payload = json.loads(request.data)
            headers = {name.lower(): value for name, value in request.header_items()}
            calls.append((payload["method"], payload.get("id"), headers))
            result = {
                "initialize": {"protocolVersion": "2025-03-26"},
                "tools/list": {"tools": [{"name": "pfr_check_images"}]},
                "tools/call": {"structuredContent": {"recognition_profile_id": "fixture"}},
            }
            method = payload["method"]
            response_headers = Message()
            response_headers["Content-Type"] = "text/event-stream" if method == "tools/call" else "application/json"
            if method == "initialize":
                response_headers["Mcp-Session-Id"] = "fixture-session"
            body = "" if "id" not in payload else json.dumps({
                "jsonrpc": "2.0", "id": payload["id"], "result": result[method],
            })
            if method == "tools/call":
                body = f"data: {body}\n\n"
            response = BytesIO(body.encode())
            response.headers = response_headers
            return response

        with patch("faceflow.pfr.urlopen", side_effect=send):
            client = PfrClient("https://example.test/mcp")
            for _ in range(3):
                result = client.check_images([{"client_id": "fixture"}])
                self.assertEqual(result["structuredContent"]["recognition_profile_id"], "fixture")
        self.assertEqual([(method, request_id) for method, request_id, _ in calls], [
            ("initialize", 1), ("notifications/initialized", None), ("tools/list", 2),
            ("tools/call", 3), ("tools/call", 4), ("tools/call", 5),
        ])
        self.assertNotIn("mcp-session-id", calls[0][2])
        for _, _, headers in calls[1:]:
            self.assertEqual(headers["mcp-session-id"], "fixture-session")
            self.assertEqual(headers["mcp-protocol-version"], "2025-03-26")


class DemoTests(unittest.TestCase):
    def test_mock_receipt_is_stable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initial = run_demo(root)
            repeated = run_demo(root)
            self.assertEqual(initial["mock_receipt"], repeated["mock_receipt"])
            self.assertEqual(initial["ledger_event_count"], repeated["ledger_event_count"])
            self.assertEqual(repeated["intake"]["counts"]["unchanged"], 2)
            receipt = json.loads((root / "SIM-001.mock-receipt.json").read_text())
            self.assertEqual(receipt["sha256"], hashlib.sha256((root / receipt["artifact"]).read_bytes()).hexdigest())
            self.assertTrue(receipt["simulation"])
            self.assertFalse(receipt["real_publication"])
            self.assertFalse(repeated["blocked_example"]["production_allowed"])


class PreviewTests(unittest.TestCase):
    def test_run_lock_releases_after_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with self.assertRaisesRegex(RuntimeError, "interrupted"), run_lock(directory):
                with self.assertRaisesRegex(ValueError, "Another process"), run_lock(directory):
                    self.fail("Two workers entered the same run")
                raise RuntimeError("interrupted")
            with run_lock(directory):
                self.assertTrue(directory.is_dir())

    def test_pfr_batch_resume_reuses_receipt_and_stops_at_unknown(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            crop = directory / "crop.png"
            crop.write_bytes(b"fixture crop")
            candidates = [{"client_id": f"face-{index}", "crop": crop.name} for index in range(11)]

            def first_batch(images):
                return {"structuredContent": {"recognition_profile_id": "fixture", "items": [
                    {"client_id": image["client_id"], "index": index, "status": "SUCCEEDED",
                     "reason": "NO_MATCH", "is_public_figure": False}
                    for index, image in enumerate(images)
                ]}}

            check = Mock(side_effect=[first_batch(candidates[:10]), TimeoutError("lost response")])
            with self.assertRaises(TimeoutError):
                screen_candidates(check, directory, candidates)
            self.assertEqual(check.call_count, 2)
            check.reset_mock()
            with self.assertRaisesRegex(ValueError, "requires reconciliation"):
                screen_candidates(check, directory, candidates)
            check.assert_not_called()

    def test_supplemental_sampling_targets_gaps_and_respects_both_limits(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "scene-timeline.log").write_text("".join(
                f"frame:{index} pts:{index} pts_time:{index / 30}\nlavfi.scd.score=0\n" for index in range(60)
            ))
            shots = {"frame_count": 60, "segments": [
                {"segment": index + 1, "start_frame": index * 20, "last_frame": index * 20 + 19}
                for index in range(3)
            ], "samples": [
                {"segment": index + 1, "frame": index * 20 + 9} for index in range(3)
            ]}
            with patch("faceflow.shots.extract_frames") as extract:
                count = supplement_samples(None, Path("source.mp4"), directory, shots, {1, 3}, limit=3, per_shot=2)
            self.assertEqual(count, 3)
            extra = extract.call_args.args[3]
            self.assertEqual([item["segment"] for item in extra], [1, 1, 3])
            frames = [item["frame"] for item in shots["samples"]]
            self.assertEqual(frames, sorted(set(frames)))
            self.assertEqual([item["seconds"] for item in extra], [item["frame"] / 30 for item in extra])

    def test_comparison_aligns_frames_with_different_timestamp_precision(self):
        runtime = LocalRuntime(Path(__file__).resolve().parents[1])
        if not all((runtime.bin / name).is_file() for name in ("ffmpeg.exe", "ffprobe.exe")):
            self.skipTest("project FFmpeg is not installed")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "source.mp4"
            runtime.run([
                *ffmpeg(runtime), "-f", "lavfi", "-i", "testsrc2=size=80x120:rate=30",
                "-vf", "settb=1/1000", "-enc_time_base", "1/1000",
                "-fps_mode", "passthrough", "-video_track_timescale", "16000",
                "-frames:v", "18", "-c:v", "libx264", source,
            ], directory / "source.log", 30)
            video, audio_count = probe(runtime, source, directory / "source.json")
            _, comparison = assemble(runtime, directory, source, [], {}, video, audio_count)
            comparison_video, _ = probe(runtime, comparison, directory / "comparison.json")
            self.assertEqual(comparison_video["nb_frames"], video["nb_frames"])

    def test_codex_choices_cover_only_hit_tracks(self):
        root = Path(__file__).resolve().parents[1]
        run_id = "PREVIEW-0123456789ab"
        report = {"directory": run_id, "supplied_replacement": None, "targets": [{"track_id": 1}, {"track_id": 2}]}
        plan = {1: [{"track_id": 1}, {"track_id": 2}], 2: [{"track_id": 1}]}
        tracks = [
            {"track_id": 1, "preset_id": "portrait-18", "reason": "Similar jaw width"},
            {"track_id": 2, "preset_id": "portrait-17", "reason": "Clear eyes and neutral lighting"},
        ]
        choices = {"run_id": run_id, "tracks": tracks}
        self.assertEqual(codex_replacements(root, report, plan, choices)[1]["reason"], "Similar jaw width")
        for invalid in (
            {"run_id": "PREVIEW-000000000000"},
            {"tracks": tracks[:1]},
            {"tracks": tracks + [tracks[0] | {"track_id": 3}]},
            {"tracks": tracks + tracks[:1]},
            {"tracks": [tracks[0] | {"preset_id": "default"}, tracks[1]]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                codex_replacements(root, report, plan, choices | invalid)

    def test_prepare_reuses_the_existing_receipt(self):
        def finish(*arguments):
            directory, report = arguments[-2:]
            report.update(stage="codex_selection", status="awaiting_codex_selection")
            write_json(directory / "receipt.json", report)
            return report

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "video.mp4"
            source.write_bytes(b"fixture")
            with patch("faceflow.preview.create_preview", side_effect=[OSError("interrupted analysis")]):
                with self.assertRaisesRegex(ValueError, "interrupted analysis"):
                    run_preview(root, source, defer_render=True)
            with patch("faceflow.preview.create_preview", side_effect=finish) as create:
                prepared = run_preview(root, source, defer_render=True)
                self.assertEqual(run_preview(root, source, defer_render=True), prepared)
                create.assert_called_once()

    def test_only_reviewed_real_render_becomes_final_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for scope, simulation, run_id in (
                ("demo", True, "PREVIEW-0123456789ab"),
                ("review", False, "PREVIEW-123456789abc"),
            ):
                directory = root / "runs" / scope / run_id
                directory.mkdir(parents=True)
                source = directory / "original.mp4"
                rendered = directory / "swap-preview.mp4"
                source.write_bytes(b"source")
                rendered.write_bytes(b"rendered")
                receipt = {
                    "stage": "complete", "simulation": simulation, "face_swap_rendered": True,
                    "inconclusive_tracks": [], "unrendered_targets": [], "requirement": None,
                    "source": str(source), "source_sha256": file_sha256(source),
                    "preview": str(rendered), "preview_sha256": file_sha256(rendered),
                }
                (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
                review = {"decision": "local_ready", "notes": "Checked both cuts"}
                result = review_preview(root, run_id, review)
                self.assertEqual(review_preview(root, run_id, review), result)
                self.assertEqual("final_video" in result, not simulation)
                if simulation:
                    self.assertFalse((root / "outputs" / run_id).exists())
                else:
                    self.assertEqual(Path(result["final_video"]).read_bytes(), b"rendered")
                    delivery = json.loads(Path(result["delivery_receipt"]).read_text(encoding="utf-8"))
                    self.assertFalse(delivery["submitted_to_requirement"])

    def test_local_export_requires_review_for_each_coverage_gap(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_id = "PREVIEW-123456789abc"
            directory = root / "runs/review" / run_id
            directory.mkdir(parents=True)
            source = directory / "original.mp4"
            rendered = directory / "swap-preview.mp4"
            source.write_bytes(b"source")
            rendered.write_bytes(b"rendered")
            receipt = {
                "stage": "complete", "simulation": False, "face_swap_rendered": True,
                "inconclusive_tracks": [{"track_id": 3}], "samples_without_detected_faces": [{"frame": 31}],
                "unrendered_targets": [], "requirement": None,
                "source": str(source), "source_sha256": file_sha256(source),
                "preview": str(rendered), "preview_sha256": file_sha256(rendered),
            }
            path = directory / "receipt.json"
            path.write_text(json.dumps(receipt), encoding="utf-8")
            review = {"decision": "local_ready", "notes": "Checked the cut manually"}
            with self.assertRaises(ValueError):
                review_preview(root, run_id, review)
            coverage = {
                "tracks": {"3": "The box marks a graphic overlay in the original frame."},
                "frames": {"31": "A motion blur between clear frames of the same screened person."},
            }
            with self.assertRaises(ValueError):
                review_preview(root, run_id, review | {"coverage": {"tracks": coverage["tracks"]}})
            with self.assertRaises(ValueError):
                review_preview(root, run_id, review | {"coverage": coverage | {"frames": {"31": " "}}})
            blocked = receipt | {"unrendered_targets": [{"track_id": 1, "segments": [2]}]}
            path.write_text(json.dumps(blocked), encoding="utf-8")
            with self.assertRaises(ValueError):
                review_preview(root, run_id, review | {"coverage": coverage})
            path.write_text(json.dumps(receipt), encoding="utf-8")
            review["coverage"] = coverage
            result = review_preview(root, run_id, review)
            self.assertEqual(review_preview(root, run_id, review), result)
            self.assertEqual(result["coverage"], coverage)
            self.assertEqual(Path(result["final_video"]).read_bytes(), b"rendered")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), receipt)

    def test_preview_checks_ledger_before_processing_and_records_the_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ledger_path = root / "state/ledger.sqlite3"
            revision = "2026-12-01T00:00:00Z"
            item = {"id": "example", "code": "example", "updatedAt": revision, "title": "Summary"}
            requirement = {"id": item["id"], "revision": revision}
            with self.assertRaisesRegex(ValueError, "No requirement ledger"):
                run_preview(root, "video.mp4", requirement=requirement)
            self.assertFalse(ledger_path.exists())
            with Ledger(ledger_path) as ledger:
                ledger.ingest({"view": "summary", "items": [item]})
                requirement["evidence_version"] = ledger.report()["items"][0]["evidence_version"]
                ledger.ingest({"view": "blind_brief", "items": [{**item, "description": "New evidence"}]})
                current = ledger.report()["items"][0]["evidence_version"]
            with patch("faceflow.preview.create_preview", side_effect=lambda *args: args[-1]) as create:
                for changes, error in (
                    ({}, "stale evidence_version"),
                    ({"id": "missing"}, "Unknown requirement"),
                    ({"revision": "2026-11-30T00:00:00Z"}, "stale revision"),
                ):
                    with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, error):
                        run_preview(root, "video.mp4", requirement=requirement | changes)
                create.assert_not_called()
                self.assertFalse((root / "runs").exists())
                with self.assertRaisesRegex(ValueError, "No requirement ledger"):
                    run_preview(root, "video.mp4", requirement=requirement, simulated_screen=object())
                checked = requirement | {"evidence_version": current}
                report = run_preview(root, "video.mp4", requirement=checked)
                receipt = json.loads((Path(report["directory"]) / "receipt.json").read_text(encoding="utf-8"))
                self.assertEqual(receipt["requirement"], checked)
                create.assert_called_once()

    def test_rescreening_stops_on_hit_or_two_distinct_negatives(self):
        def observation(client_id, frame, segment, score=1):
            return {
                "client_id": client_id, "crop": f"{client_id}.png", "frame": frame,
                "seconds": frame / 30, "segment": segment, "quality_score": score,
            }

        tracks = [
            {"id": 1, "observations": [
                observation("initial", 5, 1), observation("near", 6, 1, 0.99),
                observation("same-shot", 25, 1, 0.95), observation("alternate", 30, 2, 0.9),
            ]},
            {"id": 2, "observations": [
                observation("other", 6, 1), observation("second-negative", 35, 1, 0.9),
                observation("third-negative", 50, 1, 0.8),
            ]},
            {"id": 3, "observations": [{"frame": 6, "segment": 1, "issue": "overlapping_faces"}]},
            {"id": 4, "observations": [
                observation("solo", 11, 1), observation("adjacent", 12, 1, 0.9),
            ]},
            {"id": 5, "observations": [
                observation("first-hit", 12, 1), observation("unused", 40, 2, 0.9),
            ]},
            {"id": 6, "observations": [
                observation("weak", 10, 1), observation("same-shot-after-weak", 28, 1, 0.99),
                observation("only-negative", 42, 2, 0.9),
            ]},
        ]
        reasons = {
            "initial": "NO_MATCH", "alternate": "HIGH_CONFIDENCE_MATCH", "other": "NO_MATCH",
            "second-negative": "NO_MATCH", "solo": "NO_MATCH", "first-hit": "HIGH_CONFIDENCE_MATCH",
            "weak": "INSUFFICIENT_QUALITY", "only-negative": "NO_MATCH",
            "same-shot-after-weak": "INSUFFICIENT_QUALITY",
        }

        def check_images(images):
            return {"structuredContent": {"recognition_profile_id": "fixture", "items": [
                {
                    "index": index, "client_id": image["client_id"], "status": "SUCCEEDED",
                    "is_public_figure": reasons[image["client_id"]] == "HIGH_CONFIDENCE_MATCH",
                    "reason": reasons[image["client_id"]],
                }
                for index, image in enumerate(images)
            ]}}

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for track in tracks:
                for candidate in track["observations"]:
                    if "crop" in candidate:
                        (directory / candidate["crop"]).write_bytes(b"fixture")
            check = Mock(side_effect=check_images)
            results, batches = screen_tracks(check, directory, tracks)
            self.assertEqual(batches, 3)
            self.assertEqual(
                [[image["client_id"] for image in call.args[0]] for call in check.call_args_list],
                [
                    ["initial", "other", "solo", "first-hit", "weak"],
                    ["alternate", "second-negative", "only-negative"],
                    ["same-shot-after-weak"],
                ],
            )
        self.assertEqual(
            [result["screening"] for result in results],
            ["risk_detected", "no_high_match_reported", "inconclusive", "inconclusive", "risk_detected", "inconclusive"],
        )
        planned = plan_render(tracks, results)
        self.assertEqual(planned[2][0]["selection_basis"], "pfr_hit")
        self.assertEqual(planned[1][0]["selection_basis"], "local_track_match")
        self.assertEqual({item["track_id"] for anchors in planned.values() for item in anchors}, {1, 5})

    def test_replacements_bind_to_tracks_and_reject_unknown_targets(self):
        root = Path(__file__).resolve().parents[1]
        plan = {1: [{"track_id": 1}, {"track_id": 2}], 2: [{"track_id": 2}]}
        assignments = assign_replacements(root, plan, None, "default", {2: "portrait-02"})
        self.assertEqual({track: item["preset_id"] for track, item in assignments.items()}, {
            1: "portrait-01", 2: "portrait-02",
        })
        self.assertNotEqual(assignments[1]["sha256"], assignments[2]["sha256"])
        with self.assertRaisesRegex(ValueError, "No render target for track"):
            assign_replacements(root, plan, None, "default", {3: "portrait-01"})

    def test_inconclusive_and_unmatched_tracks_do_not_plan_a_render(self):
        tracks = [{"id": 1, "observations": []}, {"id": 2, "observations": []}]
        self.assertEqual(plan_render(tracks, [
            {"track_id": 1, "screening": "inconclusive"},
            {"track_id": 2, "screening": "no_high_match_reported"},
        ]), {})

    def test_auto_portrait_reuses_the_confirmed_track_look_across_shots(self):
        root = Path(__file__).resolve().parents[1]
        first = {"track_id": 1, "preset_filters": {"presentation": "male", "age": "middle", "look": "fair"}}
        confirmed = {
            "track_id": 1, "selection_basis": "pfr_hit",
            "preset_filters": {"presentation": "female", "age": "young", "look": "fair"},
        }
        assignment = assign_replacements(root, {1: [first], 2: [confirmed]}, None, "auto", {})[1]
        self.assertEqual(assignment["preset_id"], "portrait-14")
        self.assertEqual(assignment["selection"], "auto")


if __name__ == "__main__":
    unittest.main()
