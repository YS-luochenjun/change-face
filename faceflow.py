import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from faceflow.engine import doctor, run_demo
from faceflow.ledger import Ledger
from faceflow.pfr import evaluate_screening, pfr_endpoint, probe_service
from faceflow.presets import DEFAULT_PRESET_ID, FILTER_CHOICES, list_presets
from faceflow.preview import render_prepared, review_preview, run_preview
from faceflow.runtime import run_media_demo
from faceflow.shots import review_shots
from faceflow.target_demo import run_preview_demo, run_target_demo


ROOT = Path(__file__).resolve().parent


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def parse_track_presets(values):
    presets = {}
    for value in values:
        track, separator, preset = value.partition("=")
        if not separator or track not in {"1", "2"} or not preset or int(track) in presets:
            raise ValueError("Use --track-preset 1=PRESET or --track-preset 2=PRESET once per demo track")
        presets[int(track)] = preset
    return presets


def preview_summary(report):
    summary = {
        key: report[key] for key in (
            "status", "directory", "shot_count", "sampled_frames", "supplemental_frames", "pfr_images", "pfr_batches",
            "resumed_verification",
            "shots_without_detected_faces", "timing_seconds", "source", "preview", "comparison",
            "stage", "simulation", "screening_source", "requirement", "preview_created", "face_swap_rendered",
            "output", "output_is_source",
            "review_required", "inconclusive_tracks", "samples_without_detected_faces",
            "coverage_scope", "unrendered_targets", "quality_review_required", "targets",
            "supplied_replacement", "selection_elapsed_seconds", "error",
            "started_at", "finished_at",
        ) if key in report
    } | {
        "receipt": str(Path(report["directory"]) / "receipt.json"),
        "track_results": {
            name: sum(item["screening"] == name for item in report.get("screening", []))
            for name in ("risk_detected", "no_high_match_reported", "inconclusive")
        },
        "track_presets": {track: item.get("preset_id", "provided") for track, item in report.get("replacements", {}).items()},
    }
    if "verification" in report:
        summary["pixel_checks_passed"] = report["verification"]["pixel_checks_passed"]
    return summary


def main():
    parser = argparse.ArgumentParser(description="FaceFlow intake and local video preview workflow")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor")
    commands.add_parser("demo")
    presets = commands.add_parser("presets", help="List built-in synthetic replacement portraits")
    for field, choices in FILTER_CHOICES.items():
        presets.add_argument(f"--{field.replace('_', '-')}", choices=choices)
    commands.add_parser("demo-media").add_argument("--preset", default=DEFAULT_PRESET_ID)
    targets = commands.add_parser("demo-targets")
    targets.add_argument("--pfr", action="store_true")
    targets.add_argument("--preset", default=DEFAULT_PRESET_ID)
    demo_preview = commands.add_parser("demo-preview", help="Screen and edit the built-in two-person fixture")
    demo_preview.add_argument("--track-preset", action="append", default=[], metavar="TRACK=PRESET")
    demo_preview.add_argument("--verbose", action="store_true")
    commands.add_parser("demo-prepare", help="Prepare the two-person fixture with simulated PFR")
    shots = commands.add_parser("sample-shots", help="Extract local review frames from a video")
    shots.add_argument("--file", required=True)
    shots.add_argument("--person-change-at", action="append", type=float, default=[], metavar="SECONDS")
    for name, help_text in (
        ("preview", "Screen a local video and save evidence for review"),
        ("prepare", "Screen once and prepare the target crops for Codex portrait selection"),
        ("swap", "Replace PFR-confirmed faces in the original local video"),
    ):
        local_video = commands.add_parser(name, help=help_text)
        local_video.add_argument("--file", required=True)
        local_video.add_argument("--pfr-approved", required=True, action="store_true")
        local_video.add_argument("--requirement-id")
        local_video.add_argument("--requirement-revision")
        local_video.add_argument("--requirement-evidence-version")
        local_video.add_argument("--person-change-at", action="append", type=float, default=[], metavar="SECONDS")
        local_video.add_argument("--verbose", action="store_true")
        if name == "swap":
            portrait = local_video.add_mutually_exclusive_group()
            portrait.add_argument("--replacement", help="Local portrait supplied for replacement")
            portrait.add_argument("--preset", default="auto", help="Portrait ID from the catalog (default: auto)")
        elif name == "prepare":
            local_video.add_argument("--replacement", help="Local portrait supplied for replacement")
    render = commands.add_parser("render", help="Render a prepared run with Codex's portrait choices")
    render.add_argument("--run", required=True, help="PREVIEW run ID")
    render.add_argument("--choices", required=True, help="JSON file with run_id and track choices")
    render.add_argument("--verbose", action="store_true")
    review = commands.add_parser("review-run", help="Record the visual review of a completed local run")
    review.add_argument("--run", required=True)
    review.add_argument("--file", required=True)
    workbench = commands.add_parser("workbench", help="Start the read-only workbench on localhost")
    workbench.add_argument("--port", type=int, default=8769)
    commands.add_parser("pfr-probe")
    commands.add_parser("report")
    for name in ("ingest", "assess", "screen"):
        command = commands.add_parser(name)
        command.add_argument("--file", required=True)
    args = parser.parse_args()
    try:
        if args.command == "doctor":
            result = doctor(ROOT)
        elif args.command == "demo":
            result = run_demo(ROOT / "runs" / "demo")
        elif args.command == "presets":
            filters = {field: getattr(args, field) for field in FILTER_CHOICES}
            result = {"directory": "fixtures/demo", "presets": list_presets(ROOT, **filters)}
        elif args.command == "demo-media":
            result = run_media_demo(ROOT, args.preset)
        elif args.command == "demo-targets":
            result = run_target_demo(ROOT, args.pfr, args.preset)
        elif args.command == "demo-preview":
            result = run_preview_demo(ROOT, parse_track_presets(args.track_preset))
            if not args.verbose:
                result = preview_summary(result)
        elif args.command == "demo-prepare":
            result = preview_summary(run_preview_demo(ROOT, defer_render=True))
        elif args.command == "sample-shots":
            result = review_shots(ROOT, args.file, args.person_change_at)
        elif args.command in {"preview", "swap", "prepare"}:
            requirement = {
                "id": args.requirement_id, "revision": args.requirement_revision,
                "evidence_version": args.requirement_evidence_version,
            }
            if any(value is not None for value in requirement.values()) and not all(requirement.values()):
                raise ValueError("Pass --requirement-id, --requirement-revision and --requirement-evidence-version together")
            if args.requirement_id is None:
                requirement = None
            result = run_preview(
                ROOT, args.file, getattr(args, "replacement", None), args.person_change_at,
                requirement=requirement, render_local=args.command == "swap",
                preset_id=getattr(args, "preset", DEFAULT_PRESET_ID), defer_render=args.command == "prepare",
            )
            if not args.verbose:
                result = preview_summary(result)
        elif args.command == "render":
            result = render_prepared(ROOT, args.run, read_json(args.choices))
            if not args.verbose:
                result = preview_summary(result)
        elif args.command == "review-run":
            result = review_preview(ROOT, args.run, read_json(args.file))
        elif args.command == "workbench":
            from faceflow.workbench import serve

            serve(ROOT, args.port)
            return 0
        elif args.command == "pfr-probe":
            result = probe_service(pfr_endpoint(ROOT))
        elif args.command == "screen":
            result = evaluate_screening(read_json(args.file))
        else:
            with Ledger(ROOT / "state" / "ledger.sqlite3") as ledger:
                if args.command == "ingest":
                    result = ledger.ingest(read_json(args.file))
                elif args.command == "assess":
                    result = ledger.assess(read_json(args.file))
                else:
                    result = ledger.report()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "doctor" and not result["local_runtime_ready"]:
            return 1
        return 0
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired) as failure:
        print(json.dumps({"error": str(failure)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
