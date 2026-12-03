import base64
import json
import struct
import zlib
from hashlib import sha256
from pathlib import Path
from urllib.request import Request, urlopen


def pfr_endpoint(root):
    local_settings = Path(root) / "config/settings.local.json"
    if local_settings.is_file():
        endpoint = json.loads(local_settings.read_text(encoding="utf-8-sig")).get("pfr", {}).get("endpoint")
        if isinstance(endpoint, str) and endpoint.startswith("https://") and endpoint[8:].strip():
            return endpoint
    raise ValueError("Configure the authorized HTTPS PFR endpoint in config/settings.local.json")


def classify_item(item, index):
    if (
        not isinstance(item, dict) or type(item.get("index")) is not int
        or item["index"] != index or item.get("status") != "SUCCEEDED"
        or item.get("error") is not None
    ):
        return "inconclusive"
    if item.get("reason") == "HIGH_CONFIDENCE_MATCH" and item.get("is_public_figure") is True:
        return "risk_detected"
    if item.get("reason") == "NO_MATCH" and item.get("is_public_figure") is False:
        return "no_high_match_reported"
    return "inconclusive"


def evaluate_screening(payload):
    if not isinstance(payload, dict):
        raise ValueError("Expected an object containing the screening receipt")
    receipt = payload.get("structuredContent", payload)
    if not isinstance(receipt, dict):
        raise ValueError("Invalid structuredContent")
    profile = receipt.get("recognition_profile_id")
    items = receipt.get("items")
    valid_items = isinstance(items, list) and 1 <= len(items) <= 10
    results = [
        classify_item(item, index) for index, item in enumerate(items)
    ] if valid_items and isinstance(profile, str) and profile.strip() and not payload.get("isError") else []
    if "risk_detected" in results:
        result = "risk_detected"
    elif not results or "inconclusive" in results:
        result = "inconclusive"
    else:
        result = "no_high_match_reported"
    return {
        "profile_id": profile,
        "image_count": len(items) if valid_items else 0,
        "screening": result,
        "disposition": "review_required",
        "authorization_verified": False,
        "production_allowed": False,
    }


def blank_png():
    def chunk(kind, content):
        body = kind + content
        return struct.pack(">I", len(content)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 256, 256, 8, 0, 0, 0, 0)
    pixels = zlib.compress((b"\x00" + b"\xff" * 256) * 256)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


class PfrClient:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        self.request_id = 0
        self.ready = False

    def message(self, method, params, *, notification=False):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        request_id = None
        if not notification:
            self.request_id += 1
            request_id = self.request_id
            payload["id"] = request_id
        request = Request(self.endpoint, json.dumps(payload).encode("utf-8"), headers=self.headers, method="POST")
        with urlopen(request, timeout=30) as response:
            session_id = response.headers.get("Mcp-Session-Id")
            if session_id:
                self.headers["Mcp-Session-Id"] = session_id
            raw = response.read().decode("utf-8")
            if notification:
                return None
            if response.headers.get_content_type() == "text/event-stream":
                replies = [
                    json.loads(line[5:].strip())
                    for line in raw.splitlines() if line.startswith("data:")
                ]
                reply = next((item for item in replies if item.get("id") == request_id), None)
            else:
                reply = json.loads(raw)
            if not reply or reply.get("id") != request_id or "error" in reply:
                raise ValueError(f"PFR MCP {method} failed")
            return reply["result"]

    def check_images(self, images):
        if not 1 <= len(images) <= 10:
            raise ValueError("PFR accepts 1 to 10 images per call")
        if not self.ready:
            initialized = self.message("initialize", {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "faceflow", "version": "1"},
            })
            self.headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
            self.message("notifications/initialized", {}, notification=True)
            tools = self.message("tools/list", {})
            if not any(tool["name"] == "pfr_check_images" for tool in tools["tools"]):
                raise ValueError("PFR tool is unavailable")
            self.ready = True
        return self.message("tools/call", {
            "name": "pfr_check_images",
            "arguments": {"images": images},
        })


def check_images(endpoint, images):
    receipt = PfrClient(endpoint).check_images(images)
    if receipt.get("isError") is True:
        raise ValueError("PFR MCP tool returned an error")
    return receipt


def probe_service(endpoint):
    receipt = check_images(endpoint, [{
        "image_base64": base64.b64encode(blank_png()).decode("ascii"),
        "mime_type": "image/png",
        "client_id": "synthetic-blank",
    }])
    structured = receipt.get("structuredContent")
    assessment = evaluate_screening(receipt)
    items = structured.get("items") if isinstance(structured, dict) else None
    if (
        receipt.get("isError") or not isinstance(assessment["profile_id"], str) or not assessment["profile_id"].strip()
        or not isinstance(items, list) or len(items) != 1
        or not isinstance(items[0], dict)
        or type(items[0].get("index")) is not int or items[0]["index"] != 0
        or items[0].get("client_id") != "synthetic-blank"
        or items[0].get("status") != "SUCCEEDED"
        or items[0].get("is_public_figure") is not False
        or items[0].get("reason") != "NO_FACE"
        or items[0].get("error") is not None
    ):
        raise ValueError("PFR did not return the expected blank-image health response")
    return {"probe": "synthetic_blank", "reachable": True, "receipt": structured, "assessment": assessment}


def associate_crops(receipt, candidates):
    structured = receipt.get("structuredContent")
    if receipt.get("isError") or not isinstance(structured, dict):
        raise ValueError("Missing structured crop results")
    profile = structured.get("recognition_profile_id")
    items = structured.get("items")
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError("Missing crop recognition profile")
    if not isinstance(items, list) or not 1 <= len(items) <= 10 or len(items) != len(candidates):
        raise ValueError("Crop result count does not match the request")
    matches = []
    for index, (candidate, item) in enumerate(zip(candidates, items)):
        if (
            not isinstance(item, dict) or type(item.get("index")) is not int
            or item["index"] != index or item.get("client_id") != candidate["client_id"]
        ):
            raise ValueError("Crop result does not match its requested ID and index")
        matches.append({**candidate, "screening": classify_item(item, index), "pfr_reason": item.get("reason")})
    return {"profile_id": profile, "candidates": matches, "disposition": "review_required"}


def screen_candidates(check, directory, candidates, *, crop_directory=None):
    if not candidates:
        raise ValueError("Expected at least one candidate to screen")
    crops = directory if crop_directory is None else crop_directory
    associated = []
    for offset in range(0, len(candidates), 10):
        batch = candidates[offset:offset + 10]
        images = [{
            "client_id": candidate["client_id"],
            "image_base64": base64.b64encode((crops / candidate["crop"]).read_bytes()).decode("ascii"),
            "mime_type": "image/png",
        } for candidate in batch]
        name = "pfr-receipt.json" if len(candidates) <= 10 else f"pfr-receipt-{offset // 10 + 1:02d}.json"
        path = directory / name
        request_path = path.with_suffix(".request")
        fingerprint = sha256(json.dumps(images, sort_keys=True).encode("ascii")).hexdigest()
        if request_path.exists():
            if request_path.read_text(encoding="ascii") != fingerprint or not path.is_file():
                raise ValueError(f"PFR batch requires reconciliation before retry; see {request_path}")
            receipt = json.loads(path.read_text(encoding="utf-8"))
        elif path.exists():
            raise ValueError(f"PFR batch is missing its request fingerprint; see {path}")
        else:
            with request_path.open("x", encoding="ascii") as request:
                request.write(fingerprint)
            receipt = check(images)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
            temporary.replace(path)
        associated.append(associate_crops(receipt, batch))
    profiles = {result["profile_id"] for result in associated}
    if len(profiles) != 1:
        raise ValueError("Expected a single PFR recognition profile across batches")
    locations = {
        "profile_id": profiles.pop(),
        "candidates": [candidate for result in associated for candidate in result["candidates"]],
        "disposition": "review_required",
    }
    (directory / "pfr-locations.json").write_text(json.dumps(locations, indent=2), encoding="utf-8")
    return locations, len(associated)
