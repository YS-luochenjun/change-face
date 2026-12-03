import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path


ROUTES = {"media_edit", "reuse_review", "risk_review", "clarify", "out_of_scope"}


def parse_revision(value):
    if not isinstance(value, str):
        raise ValueError("updatedAt must be an ISO timestamp")
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise ValueError("updatedAt must include a timezone")
    return timestamp


def evidence_version(code, summary):
    canonical = json.dumps([code, summary], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Ledger:
    def __init__(self, path, *, read_only=False):
        path = Path(path)
        if read_only:
            if not path.is_file():
                raise ValueError("No requirement ledger; ingest the requirement first")
            self.connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(path, timeout=10)
        self.connection.row_factory = sqlite3.Row
        if read_only:
            return
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS requirements (
                id TEXT PRIMARY KEY,
                code TEXT NOT NULL,
                revision TEXT NOT NULL,
                summary TEXT NOT NULL,
                state TEXT NOT NULL,
                assessment TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                requirement_id TEXT NOT NULL,
                revision TEXT NOT NULL,
                kind TEXT NOT NULL,
                evidence TEXT NOT NULL,
                recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.connection.close()

    def event(self, requirement_id, revision, kind, evidence):
        self.connection.execute(
            "INSERT INTO events(requirement_id,revision,kind,evidence) VALUES(?,?,?,?)",
            (requirement_id, revision, kind, json.dumps(evidence, ensure_ascii=False)),
        )

    def ingest(self, payload):
        if payload.get("view") not in {"summary", "blind_brief"}:
            raise ValueError("Expected a Fireplay summary or blind_brief response")
        items = payload.get("items")
        if not isinstance(items, list):
            raise ValueError("Missing items list; query failures must not be treated as empty")
        counts = {"new": 0, "updated": 0, "evidence_added": 0, "unchanged": 0, "stale": 0}
        fields = (
            "title", "description", "refText", "assetType", "aiMode", "quantity", "locales",
            "priority", "requestDate", "status", "canBindMaterials",
            "canUpdateStatus",
        )
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            for item in items:
                requirement_id, code, revision = item["id"], item["code"], item["updatedAt"]
                if not all(isinstance(value, str) and value.strip() for value in (requirement_id, code)):
                    raise ValueError("Requirement identity is incomplete")
                timestamp = parse_revision(revision)
                summary = {key: item[key] for key in fields if key in item}
                description = summary.get("description")
                if payload["view"] == "summary" and (
                    description is None or (isinstance(description, str) and not description.strip())
                ):
                    summary.pop("description", None)
                current = self.connection.execute(
                    "SELECT * FROM requirements WHERE id=?", (requirement_id,)
                ).fetchone()
                if current and timestamp < parse_revision(current["revision"]):
                    counts["stale"] += 1
                    continue
                if current and timestamp == parse_revision(current["revision"]):
                    previous = json.loads(current["summary"])
                    merged = previous | summary
                    if merged != previous or code != current["code"]:
                        self.connection.execute(
                            "UPDATE requirements SET code=?,summary=?,state=?,assessment=NULL WHERE id=?",
                            (code, json.dumps(merged, ensure_ascii=False), "discovered", requirement_id),
                        )
                        self.event(requirement_id, current["revision"], "evidence_added", {"code": code, **summary})
                        counts["evidence_added"] += 1
                    else:
                        counts["unchanged"] += 1
                    continue
                self.connection.execute(
                    """INSERT INTO requirements VALUES(?,?,?,?,?,NULL)
                    ON CONFLICT(id) DO UPDATE SET code=excluded.code,revision=excluded.revision,
                    summary=excluded.summary,state=excluded.state,assessment=NULL""",
                    (requirement_id, code, revision, json.dumps(summary, ensure_ascii=False), "discovered"),
                )
                counts["updated" if current else "new"] += 1
                self.event(requirement_id, revision, "version_seen", summary)
        return {"mode": "local_read_only", "counts": counts}

    def current_requirement(self, requirement_id, revision, version):
        timestamp = parse_revision(revision)
        current = self.connection.execute(
            "SELECT id,revision,code,summary,assessment FROM requirements WHERE id=?", (requirement_id,)
        ).fetchone()
        if current is None or parse_revision(current["revision"]) != timestamp:
            raise ValueError("Unknown requirement or stale revision")
        if version != evidence_version(current["code"], json.loads(current["summary"])):
            raise ValueError("Missing or stale evidence_version; read the current report")
        return current

    def assess(self, assessment):
        requirement_id = assessment["requirement_id"]
        revision = assessment["revision"]
        version = assessment.get("evidence_version")
        route = assessment["route"]
        reason = assessment["reason"]
        missing = assessment.get("missing", [])
        if route not in ROUTES or not isinstance(reason, str) or not reason.strip():
            raise ValueError("A supported route and nonempty evidence-based reason are required")
        if not isinstance(missing, list) or not all(isinstance(value, str) for value in missing):
            raise ValueError("missing must be a list of strings")
        evidence = json.dumps(
            {"route": route, "reason": reason, "missing": missing, "evidence_version": version},
            ensure_ascii=False,
        )
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.current_requirement(requirement_id, revision, version)
            if current["assessment"] != evidence:
                self.connection.execute(
                    "UPDATE requirements SET state=?,assessment=? WHERE id=?",
                    ("review_required", evidence, requirement_id),
                )
                self.event(requirement_id, current["revision"], "assessed", json.loads(evidence))
        return {"requirement_id": requirement_id, "state": "review_required", "route": route}

    def report(self):
        rows = self.connection.execute(
            "SELECT * FROM requirements ORDER BY revision DESC, id"
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["summary"] = json.loads(item["summary"])
            item["evidence_version"] = evidence_version(item["code"], item["summary"])
            item["assessment"] = json.loads(item["assessment"]) if item["assessment"] else None
            items.append(item)
        events = self.connection.execute("SELECT count(*) FROM events").fetchone()[0]
        return {"mode": "local_read_only", "count": len(items), "event_count": events, "items": items}
