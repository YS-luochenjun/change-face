import hashlib
import json
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from faceflow.engine import run_demo
from faceflow.ledger import Ledger
from faceflow.pfr import associate_crops, evaluate_screening
from faceflow.presets import FILTER_CHOICES, list_presets, resolve_preset
from faceflow.preview import plan_render, screen_tracks
from faceflow.shots import plan_shots
from faceflow.target_demo import screen_candidates


class PresetTests(unittest.TestCase):
    def test_catalog_resolves_distinct_images_and_keeps_default(self):
        root = Path(__file__).resolve().parents[1]
        presets = list_presets(root)
        ids = [preset["id"] for preset in presets]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(resolve_preset(root)[0], root / "fixtures/demo/synthetic_default.png")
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
        presets = [preset for preset in list_presets(root) if preset["id"] != "default"]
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
        def screen(endpoint, images):
            return {"structuredContent": {"recognition_profile_id": "fixture", "items": [
                {"index": index, "client_id": image["client_id"], "status": "SUCCEEDED",
                 "is_public_figure": False, "reason": "NO_MATCH"}
                for index, image in enumerate(images)
            ]}}

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "crop.png").write_bytes(b"mock image")
            candidates = [{"client_id": f"face-{index}", "crop": "crop.png"} for index in range(11)]
            with patch("faceflow.target_demo.check_images", side_effect=screen) as check:
                self.assertEqual(screen_candidates("fixture", directory, candidates), 2)
            self.assertEqual([len(call.args[1]) for call in check.call_args_list], [10, 1])
            locations = json.loads((directory / "pfr-locations.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [candidate["client_id"] for candidate in locations["candidates"]],
            [candidate["client_id"] for candidate in candidates],
        )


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
    def test_only_inconclusive_tracks_are_rescreened(self):
        tracks = [
            {"id": 1, "observations": [
                {"client_id": "initial", "crop": "initial.png", "frame": 5, "segment": 1, "quality_score": 1},
                {"client_id": "alternate", "crop": "alternate.png", "frame": 30, "segment": 2, "quality_score": 0.9},
            ]},
            {"id": 2, "observations": [
                {"client_id": "other", "crop": "other.png", "frame": 6, "segment": 1, "quality_score": 1},
                {"client_id": "unused", "crop": "unused.png", "frame": 35, "segment": 2, "quality_score": 0.9},
            ]},
            {"id": 3, "observations": [{"frame": 6, "segment": 1, "issue": "overlapping_faces"}]},
        ]
        reasons = {"initial": "NO_FACE", "alternate": "HIGH_CONFIDENCE_MATCH", "other": "NO_MATCH"}

        def check_images(endpoint, images):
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
            for crop in ("initial", "alternate", "other"):
                (directory / f"{crop}.png").write_bytes(b"fixture")
            with patch("faceflow.target_demo.check_images", side_effect=check_images) as check:
                results = screen_tracks("fixture", directory, tracks)
            self.assertEqual(
                [[image["client_id"] for image in call.args[1]] for call in check.call_args_list],
                [["initial", "other"], ["alternate"]],
            )
        self.assertEqual(
            [result["screening"] for result in results],
            ["risk_detected", "no_high_match_reported", "inconclusive"],
        )
        planned = plan_render(tracks, results)
        self.assertEqual(planned[2][0]["selection_basis"], "pfr_hit")
        self.assertEqual(planned[1][0]["selection_basis"], "local_track_match")
        self.assertEqual({item["track_id"] for anchors in planned.values() for item in anchors}, {1})

    def test_inconclusive_and_unmatched_tracks_do_not_plan_a_render(self):
        tracks = [{"id": 1, "observations": []}, {"id": 2, "observations": []}]
        self.assertEqual(plan_render(tracks, [
            {"track_id": 1, "screening": "inconclusive"},
            {"track_id": 2, "screening": "no_high_match_reported"},
        ]), {})


if __name__ == "__main__":
    unittest.main()
