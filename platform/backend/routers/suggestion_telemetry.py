# SPDX-License-Identifier: MPL-2.0
"""Suggestion telemetry — impression ingest + aggregate summary (card T9).

POST /api/suggestion-telemetry          — append one JSONL line per shown/accepted/dismissed event.
GET  /api/suggestion-telemetry/summary  — counts per (event, tier, category) + total.

Storage: append-only JSONL at workspace/suggestion_telemetry.jsonl — an UNTRACKED runtime
artifact (never committed). TELEMETRY_PATH is a module-level constant that tests monkeypatch
to tmp_path; both endpoints reference it at call time.
"""

import json
import logging
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from middleware.auth_middleware import verify_access_token

router = APIRouter(tags=["suggestion-telemetry"])

# Runtime artifact — never committed; tests monkeypatch this to tmp_path.
TELEMETRY_PATH = Path(__file__).resolve().parents[1] / "workspace" / "suggestion_telemetry.jsonl"

CurrentUser = Annotated[dict[str, Any], Depends(verify_access_token)]


class SuggestionTelemetryEvent(BaseModel):
    """One suggestion impression event. label_hash only — raw label text never crosses the wire."""

    event: Literal["shown", "accepted", "dismissed"]
    tier: Literal["local", "index", "llm"]
    category: str
    provider: str
    cm_tool: str
    label_hash: str


@router.post("/api/suggestion-telemetry")
async def ingest_suggestion_telemetry(
    body: SuggestionTelemetryEvent, user: CurrentUser
) -> dict[str, bool]:
    """Append one JSON line {**event, "ts": epoch_seconds_float}. Write failures are logged
    and swallowed — the endpoint still returns 200 (telemetry must never surface a server error)."""
    record = {**body.model_dump(), "ts": time.time()}
    try:
        TELEMETRY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with TELEMETRY_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception as e:  # noqa: BLE001 - a failed telemetry write is invisible to the client
        logging.getLogger(__name__).warning(f"suggestion telemetry write failed: {e}")
    return {"ok": True}


@router.get("/api/suggestion-telemetry/summary")
async def suggestion_telemetry_summary(user: CurrentUser) -> dict[str, Any]:
    """Aggregate counts per (event, tier, category) as "event|tier|category" keys.
    Missing file -> empty summary. Corrupt/non-object lines skipped. Never 500s."""
    counts: dict[str, int] = {}
    total = 0
    try:
        if TELEMETRY_PATH.is_file():
            with TELEMETRY_PATH.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    key = f"{record.get('event')}|{record.get('tier')}|{record.get('category')}"
                    counts[key] = counts.get(key, 0) + 1
                    total += 1
    except Exception as e:  # noqa: BLE001 - unreadable store degrades to an empty summary
        logging.getLogger(__name__).warning(f"suggestion telemetry summary read failed: {e}")
        return {"counts": {}, "total": 0}
    return {"counts": counts, "total": total}
