import base64
import json
import struct
import zlib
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


def check_images(endpoint, images):
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    def message(method, params, request_id=None):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            payload["id"] = request_id
        request = Request(endpoint, json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with urlopen(request, timeout=30) as response:
            session_id = response.headers.get("Mcp-Session-Id")
            if session_id:
                headers["Mcp-Session-Id"] = session_id
            raw = response.read().decode("utf-8")
            if request_id is None:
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

    initialized = message("initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "faceflow", "version": "1"},
    }, 1)
    headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
    message("notifications/initialized", {})
    tools = message("tools/list", {}, 2)
    if not any(tool["name"] == "pfr_check_images" for tool in tools["tools"]):
        raise ValueError("PFR tool is unavailable")
    receipt = message("tools/call", {
        "name": "pfr_check_images",
        "arguments": {"images": images},
    }, 3)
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
