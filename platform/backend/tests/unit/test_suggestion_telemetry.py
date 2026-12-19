# SPDX-License-Identifier: MPL-2.0
"""Card T9 — suggestion telemetry router tests (no DB, no network, no Keycloak).

Strategy cloned from ``tests/unit/test_prompt_suggestions_api.py``: build a MINIMAL FastAPI
app containing only :mod:`routers.suggestion_telemetry`, then neutralise auth via
``app.dependency_overrides[verify_access_token]`` and redirect the JSONL sink to ``tmp_path``
via ``monkeypatch.setattr(st, "TELEMETRY_PATH", ...)`` (the module constant is read at CALL
time inside both endpoints, so the patch lands cleanly).

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_suggestion_telemetry.py -q
"""

import json
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.suggestion_telemetry as st  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402

TEST_USER = {"uid": "uid-telemetry-tester", "email": "telemetry@example.com", "role": "admin"}

VALID_EVENT = {
    "event": "shown",
    "tier": "local",
    "category": "network",
    "provider": "aws",
    "cm_tool": "none",
    "label_hash": "abc123",
}


def _build_app(with_auth_override: bool = True) -> FastAPI:
    app = FastAPI()
    app.include_router(st.router)
    if with_auth_override:
        app.dependency_overrides[verify_access_token] = lambda: dict(TEST_USER)
    return app


@pytest.fixture()
def telemetry_path(tmp_path: Path, monkeypatch) -> Path:
    """Redirect the JSONL sink into tmp_path so nothing ever touches workspace/."""
    path = tmp_path / "suggestion_telemetry.jsonl"
    monkeypatch.setattr(st, "TELEMETRY_PATH", path)
    return path


@pytest.fixture()
def client(telemetry_path) -> TestClient:
    return TestClient(_build_app())


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_post_requires_auth(telemetry_path):
    """Without the dependency override the endpoint is 401 (auth rides verify_access_token)."""
    client = TestClient(_build_app(with_auth_override=False))
    resp = client.post("/api/suggestion-telemetry", json=VALID_EVENT)
    assert resp.status_code == 401


def test_post_valid_appends_jsonl_line(client, telemetry_path):
    before = time.time()
    resp = client.post("/api/suggestion-telemetry", json=VALID_EVENT)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert telemetry_path.is_file()
    lines = telemetry_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["ts"] > 0
    assert record["ts"] <= time.time() + 5
    assert {k: v for k, v in record.items() if k != "ts"} == VALID_EVENT


@pytest.mark.parametrize(
    "bad_payload",
    [
        {**VALID_EVENT, "event": "viewed"},  # event outside the Literal
        {**VALID_EVENT, "tier": "unknown"},  # tier outside the Literal
        {k: v for k, v in VALID_EVENT.items() if k != "label_hash"},  # missing field
    ],
    ids=["bad-event", "bad-tier", "missing-label-hash"],
)
def test_post_invalid_payload_returns_422(client, bad_payload):
    resp = client.post("/api/suggestion-telemetry", json=bad_payload)
    assert resp.status_code == 422


def test_summary_after_ingests_returns_correct_counts(client):
    client.post("/api/suggestion-telemetry", json=VALID_EVENT)
    client.post("/api/suggestion-telemetry", json=VALID_EVENT)
    client.post(
        "/api/suggestion-telemetry",
        json={**VALID_EVENT, "event": "accepted", "tier": "index", "category": "compute"},
    )
    resp = client.get("/api/suggestion-telemetry/summary")
    assert resp.status_code == 200
    assert resp.json() == {
        "counts": {"shown|local|network": 2, "accepted|index|compute": 1},
        "total": 3,
    }


def test_summary_missing_file_returns_empty(client, telemetry_path):
    assert not telemetry_path.exists()
    resp = client.get("/api/suggestion-telemetry/summary")
    assert resp.status_code == 200
    assert resp.json() == {"counts": {}, "total": 0}


def test_summary_skips_corrupt_lines(client, telemetry_path):
    valid = {**VALID_EVENT, "ts": time.time()}
    telemetry_path.write_text(
        json.dumps(valid) + "\n" + 'not json{{{\n' + "[1,2]\n" + "\n",
        encoding="utf-8",
    )
    resp = client.get("/api/suggestion-telemetry/summary")
    assert resp.status_code == 200
    assert resp.json() == {"counts": {"shown|local|network": 1}, "total": 1}


def test_post_write_failure_still_returns_200(client, tmp_path, monkeypatch):
    """Point TELEMETRY_PATH at an existing DIRECTORY — open('a') raises IsADirectoryError;
    the endpoint must swallow it and still return 200 {"ok": true}."""
    monkeypatch.setattr(st, "TELEMETRY_PATH", tmp_path)  # tmp_path IS a directory
    resp = client.post("/api/suggestion-telemetry", json=VALID_EVENT)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
