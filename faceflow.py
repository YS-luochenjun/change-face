import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from faceflow.engine import doctor, run_demo
from faceflow.ledger import Ledger
from faceflow.pfr import evaluate_screening, pfr_endpoint, probe_service
from faceflow.presets import FILTER_CHOICES, list_presets
from faceflow.preview import run_preview
from faceflow.runtime import run_media_demo
from faceflow.shots import review_shots
from faceflow.target_demo import run_target_demo


ROOT = Path(__file__).resolve().parent


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def main():
    parser = argparse.ArgumentParser(description="FaceFlow intake and local video preview workflow")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor")
    commands.add_parser("demo")
    presets = commands.add_parser("presets", help="List built-in synthetic replacement portraits")
    for field, choices in FILTER_CHOICES.items():
        presets.add_argument(f"--{field.replace('_', '-')}", choices=choices)
    commands.add_parser("demo-media").add_argument("--preset", default="default")
    targets = commands.add_parser("demo-targets")
    targets.add_argument("--pfr", action="store_true")
    targets.add_argument("--preset", default="default")
    shots = commands.add_parser("sample-shots", help="Extract local review frames from a video")
    shots.add_argument("--file", required=True)
    shots.add_argument("--person-change-at", action="append", type=float, default=[], metavar="SECONDS")
    preview = commands.add_parser("preview", help="Screen and edit a local video using the approved PFR service")
    preview.add_argument("--file", required=True)
    preview.add_argument("--replacement")
    preview.add_argument("--pfr-approved", required=True, action="store_true")
    preview.add_argument("--requirement-id")
    preview.add_argument("--requirement-revision")
    preview.add_argument("--person-change-at", action="append", type=float, default=[], metavar="SECONDS")
    preview.add_argument("--verbose", action="store_true")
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
        elif args.command == "sample-shots":
            result = review_shots(ROOT, args.file, args.person_change_at)
        elif args.command == "preview":
            if (args.requirement_id is None) != (args.requirement_revision is None):
                raise ValueError("Pass both --requirement-id and --requirement-revision")
            requirement = None if args.requirement_id is None else {
                "id": args.requirement_id, "revision": args.requirement_revision,
            }
            result = run_preview(ROOT, args.file, args.replacement, args.person_change_at, requirement=requirement)
            if not args.verbose:
                result = {
                    key: result[key] for key in (
                        "status", "directory", "shot_count", "sampled_frames", "pfr_images",
                        "shots_without_detected_faces", "timing_seconds", "preview", "comparison",
                        "stage", "simulation", "screening_source", "requirement", "preview_created",
                        "review_required", "inconclusive_tracks", "samples_without_detected_faces",
                    ) if key in result
                } | {
                    "receipt": str(Path(result["directory"]) / "receipt.json"),
                    "track_results": {
                        name: sum(item["screening"] == name for item in result["screening"])
                        for name in ("risk_detected", "no_high_match_reported", "inconclusive")
                    },
                }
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
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as failure:
        print(json.dumps({"error": str(failure)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
