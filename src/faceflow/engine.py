import ast
import hashlib
import json
import shutil
import sys
from pathlib import Path

from .ledger import Ledger, evidence_version
from .pfr import evaluate_screening
from .runtime import LocalRuntime


def doctor(root):
    settings = json.loads((root / "config" / "settings.json").read_text(encoding="utf-8"))
    runtime = LocalRuntime(root)
    facefusion = runtime.engine
    metadata = facefusion / "facefusion" / "metadata.py"
    version = None
    if metadata.is_file():
        tree = ast.parse(metadata.read_text(encoding="utf-8-sig"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "METADATA"
                for target in node.targets
            ):
                version = ast.literal_eval(node.value).get("version")
                break
    missing = runtime.missing()
    return {
        "mode": settings["mode"],
        "python": sys.executable,
        "facefusion_root": str(facefusion),
        "facefusion_source_present": (facefusion / "facefusion.py").is_file(),
        "facefusion_version": version,
        "expected_facefusion_version": runtime.manifest["facefusion_version"],
        "facefusion_inference_verified": False,
        "local_runtime_ready": not missing and version == runtime.manifest["facefusion_version"],
        "local_python": str(runtime.python),
        "local_packages": str(runtime.packages),
        "missing_runtime_files": missing,
        "local_ffmpeg": str(runtime.bin / "ffmpeg.exe") if (runtime.bin / "ffmpeg.exe").is_file() else None,
        "ffmpeg_in_path": shutil.which("ffmpeg"),
        "fireplay_live_write_enabled": False,
    }


def run_demo(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    revision = "2026-12-01T00:00:00Z"
    payload = {
        "view": "summary",
        "items": [
            {"id": "SIM-001", "code": "SIM-001", "updatedAt": revision, "title": "虚构媒体加工练习"},
            {"id": "SIM-002", "code": "SIM-002", "updatedAt": revision, "title": "虚构授权不明练习"},
        ],
    }
    with Ledger(directory / "ledger.sqlite3") as ledger:
        intake = ledger.ingest(payload)
        ledger.assess({
            "requirement_id": "SIM-001", "revision": revision, "route": "media_edit",
            "evidence_version": evidence_version("SIM-001", {"title": payload["items"][0]["title"]}),
            "reason": "虚构测试任务，产物仅为测试文本", "missing": [],
        })
        ledger.assess({
            "requirement_id": "SIM-002", "revision": revision, "route": "risk_review",
            "evidence_version": evidence_version("SIM-002", {"title": payload["items"][1]["title"]}),
            "reason": "虚构的授权缺失", "missing": ["授权依据"],
        })
        report = ledger.report()
    screening = evaluate_screening({
        "recognition_profile_id": "SIMULATED",
        "items": [{"index": 0, "status": "SUCCEEDED", "is_public_figure": True,
                   "reason": "HIGH_CONFIDENCE_MATCH", "error": None}],
    })
    artifact = directory / "SIM-001.mock.txt"
    content = b"SIMULATION ONLY: no media processing or platform publication performed.\n"
    if artifact.exists() and artifact.read_bytes() != content:
        raise ValueError("Existing simulation artifact differs; preserve it for investigation")
    if not artifact.exists():
        artifact.write_bytes(content)
    receipt = {
        "simulation": True,
        "requirement_id": "SIM-001",
        "revision": revision,
        "status": "mock_delivered",
        "artifact": artifact.name,
        "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        "real_publication": False,
    }
    receipt_path = directory / "SIM-001.mock-receipt.json"
    if receipt_path.exists():
        if json.loads(receipt_path.read_text(encoding="utf-8")) != receipt:
            raise ValueError("Existing simulation receipt does not match")
    else:
        receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return {
        "simulation": True,
        "intake": intake,
        "ledger_count": report["count"],
        "ledger_event_count": report["event_count"],
        "mock_receipt": receipt,
        "blocked_example": {"requirement_id": "SIM-002", **screening},
        "receipt_path": str(receipt_path),
    }
