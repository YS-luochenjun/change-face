import json
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .ledger import Ledger
from .presets import list_presets, resolve_preset
from .preview import preview_directory, read_json


MEDIA_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
}


def run_assets(root, directory, receipt):
    candidates = {key: receipt[key] for key in ("source", "preview", "comparison") if receipt.get(key)}
    for target in receipt.get("targets", []):
        candidates[f"crop-{target['track_id']}"] = directory / target["pfr_hit_crop"]
    for track_id, replacement in receipt.get("replacements", {}).items():
        if replacement.get("preset_id", "").startswith("portrait-"):
            image, _ = resolve_preset(root, replacement["preset_id"])
            candidates[f"portrait-{track_id}"] = image
        elif replacement.get("path"):
            candidates[f"portrait-{track_id}"] = replacement["path"]
    delivery = root / "outputs" / directory.name
    if not receipt["simulation"] and (delivery / "delivery.json").is_file():
        candidates["final"] = delivery / "final.mp4"
    allowed = (root / "inputs", directory, root / "runs/demo/media", root / "fixtures/demo/presets", delivery)
    assets = {}
    for key, candidate in candidates.items():
        path = Path(candidate).resolve()
        if path.suffix.lower() in MEDIA_TYPES and path.is_file() and any(path.is_relative_to(base) for base in allowed):
            assets[key] = path
    return assets


def snapshot(root):
    ledger_path = root / "state/ledger.sqlite3"
    ledger_items = []
    if ledger_path.is_file():
        with Ledger(ledger_path, read_only=True) as ledger:
            ledger_items = ledger.report()["items"]
    requirements = {
        item["id"]: {
            "id": item["id"], "code": item["code"], "title": item["summary"].get("title"),
            "evidence_version": item["evidence_version"], "route": (item["assessment"] or {}).get("route"),
        } for item in ledger_items
    }
    runs = []
    for scope in ("review", "demo"):
        for receipt_path in (root / "runs" / scope).glob("PREVIEW-*/receipt.json"):
            directory = receipt_path.parent
            if directory.resolve().parent != root / "runs" / scope or receipt_path.resolve().parent != directory:
                continue
            receipt = read_json(receipt_path)
            requirement = receipt.get("requirement") or {}
            current = requirements.get(requirement.get("id"), {})
            assets = run_assets(root, directory, receipt)
            review_path = directory / "codex-review.json"
            review = read_json(review_path) if review_path.is_file() and review_path.resolve().parent == directory else None
            runs.append({
                "id": directory.name,
                "requirement_id": requirement.get("id"),
                "code": receipt.get("requirement_code") or current.get("code"),
                "stale": bool(current and requirement.get("evidence_version") != current["evidence_version"]),
                "state": receipt["status"], "stage": receipt["stage"], "simulation": receipt["simulation"],
                "started_at": receipt.get("started_at"), "shots": receipt.get("shot_count"),
                "samples": receipt.get("sampled_frames"), "pfr_images": receipt.get("pfr_images"),
                "pfr_batches": receipt.get("pfr_batches"), "timing": receipt.get("timing_seconds", {}),
                "selection_elapsed_seconds": receipt.get("selection_elapsed_seconds"),
                "audit": review,
                "technical_check": receipt.get("verification", {}).get("pixel_checks_passed"),
                "tracks": [
                    {"id": track["track_id"], "state": track["screening"], "segments": track["segments"],
                     "reasons": [item["pfr_reason"] for item in track["evidence"]]}
                    for track in receipt.get("screening", [])
                ],
                "replacements": {
                    track: {key: item[key] for key in ("preset_id", "reason", "selection") if key in item}
                    for track, item in receipt.get("replacements", {}).items()
                },
                "media": {key: f"/media/{directory.name}/{key}" for key in assets},
            })
    runs.sort(key=lambda run: run["started_at"] or "", reverse=True)
    return {"requirements": list(requirements.values()), "runs": runs, "presets": list_presets(root)}


def byte_range(value, size):
    match = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", value)
    if not match or not any(match.groups()) or size == 0:
        raise ValueError("Unsupported byte range")
    first, last = match.groups()
    start = int(first) if first else max(0, size - int(last))
    end = min(int(last), size - 1) if first and last else size - 1
    if start > end:
        raise ValueError("Range outside file")
    return start, end


def serve(root, port):
    root = Path(root).resolve()
    static = root / "workbench"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            bound_port = self.server.server_port
            if self.headers.get("Host") not in {f"127.0.0.1:{bound_port}", f"localhost:{bound_port}"}:
                self.send_error(403)
                return
            route = urlsplit(self.path).path
            static_files = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/app.css": ("app.css", "text/css; charset=utf-8"),
            }
            try:
                if route in static_files:
                    name, mime = static_files[route]
                    self.body((static / name).read_bytes(), mime)
                elif route == "/api/snapshot":
                    data = json.dumps(snapshot(root), ensure_ascii=False).encode()
                    self.body(data, "application/json; charset=utf-8")
                elif match := re.fullmatch(r"/portraits/(portrait-\d{2})", route):
                    image, _ = resolve_preset(root, match[1])
                    self.file(image)
                elif match := re.fullmatch(r"/media/(PREVIEW-[0-9a-f]{12})/([a-z0-9-]+)", route):
                    directory = preview_directory(root, match[1])
                    receipt_path = directory / "receipt.json"
                    if receipt_path.resolve().parent != directory:
                        raise ValueError("Invalid receipt path")
                    assets = run_assets(root, directory, read_json(receipt_path))
                    self.file(assets[match[2]])
                else:
                    self.send_error(404)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except (FileNotFoundError, KeyError, ValueError):
                self.send_error(404)
            except (OSError, sqlite3.Error):
                self.send_error(500)

        def send_content_headers(self, mime, length):
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")

        def body(self, data, mime):
            self.send_response(200)
            self.send_content_headers(mime, len(data))
            self.end_headers()
            self.wfile.write(data)

        def file(self, path):
            with path.open("rb") as stream:
                size = path.stat().st_size
                requested = self.headers.get("Range")
                if requested:
                    try:
                        start, end = byte_range(requested, size)
                    except ValueError:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                else:
                    start, end = 0, size - 1
                self.send_response(206 if requested else 200)
                self.send_content_headers(MEDIA_TYPES[path.suffix.lower()], end - start + 1)
                self.send_header("Accept-Ranges", "bytes")
                if requested:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                stream.seek(start)
                remaining = end - start + 1
                while remaining:
                    block = stream.read(min(remaining, 256 * 1024))
                    if not block:
                        return
                    self.wfile.write(block)
                    remaining -= len(block)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"FaceFlow Workbench  http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
