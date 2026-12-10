# SPDX-License-Identifier: MPL-2.0
"""Self-contained tests for the VFY-1.4 tofu snapshot / revert / history surface.

Covers routers/tofu.py features added on top of the VFY-0.4 stage runner:

  * pre-stage workspace snapshots (``_capture_snapshot`` + manifest),
  * ``POST /api/tofu/{sid}/revert`` restoring a snapshot over the sandbox,
  * run persistence into ``tofu_runs`` (best effort) and the ``runs`` /
    ``snapshots`` keys of the status endpoint,
  * ``GET /api/tofu/{sid}/file/{path}`` and
    ``GET /api/tofu/{sid}/snapshots/{name}/files`` readers,
  * snapshot retention (garbage collection).

No database, no redis, no container runtime and no real ``tofu`` binary are
needed: the runner, the tofu repository, the rate limiters, the db provider and
the auth dependency are all replaced with lightweight doubles (the fixture
machinery is deliberately duplicated from tests/test_tofu_router.py so this file
can evolve independently). Run with::

    cd platform/backend && python3 -m pytest tests/test_tofu_snapshots.py -q
"""

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

import repositories.tofu_repository as tofu_repo_mod  # noqa: E402
import routers.tofu as tofu_mod  # noqa: E402
import utils.workspace_security as ws_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.tofu_runner import StageResult  # noqa: E402
from utils.workspace_security import validate_path  # noqa: E402

OWNER_UID = "uid-alice"
DEFAULT_USER = {"uid": OWNER_UID, "email": "alice@example.com", "role": "user"}
MALORY_USER = {"uid": "uid-mallory", "email": "mallory@example.com", "role": "user"}

REQUIRED_STAGE_KEYS = {
    "stage",
    "attempt",
    "exit_code",
    "ok",
    "stdout_tail",
    "stderr_tail",
    "duration_ms",
    "diagnostics",
    "artifacts",
    "log_ref",
}


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class FakeRunner:
    """Stand-in for TofuRunner: records calls, returns canned StageResults."""

    def __init__(self, workspace_root, max_concurrency=1):
        self.workspace_root = str(workspace_root)
        self.max_concurrency = max_concurrency
        self.calls = []

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append(
            {"session_id": session_id, "command": command, "attempt": attempt}
        )
        return StageResult(
            stage=command,
            attempt=attempt,
            exit_code=0,
            ok=True,
            stdout_tail="",
            stderr_tail="",
            duration_ms=1,
            diagnostics=[],
            artifacts={},
            log_ref=None,
        )


class StubLimiter:
    """Records invocations and answers with a fixed decision."""

    def __init__(self, allowed=True, retry_after=0):
        self.allowed = allowed
        self.retry_after = retry_after
        self.calls = 0
        self.endpoints = []

    def check_rate_limit(self, request, endpoint=None):
        self.calls += 1
        self.endpoints.append(endpoint)
        return {
            "allowed": self.allowed,
            "limit": 10,
            "remaining": 9 if self.allowed else 0,
            "reset_time": 0,
            "retry_after": self.retry_after,
            "window": 60,
        }


class AuditAdapter:
    """db adapter double: RBAC lookups + audit-call recording."""

    def __init__(self, project=None):
        self._project = project
        self.audit_calls = []

    async def get_project(self, user_id, project_id):
        return self._project

    async def create_audit_log(self, user_id, log):
        self.audit_calls.append({"user_id": user_id, "log": log})
        return "audit-1"


class StubTofuRepository:
    """In-memory stand-in for TofuRunRepository (records every mutation)."""

    def __init__(self, rows=None, explode=False):
        self.explode = explode
        self.rows = list(rows or [])
        self.created = []
        self.finished = []

    def _guard(self):
        if self.explode:
            raise RuntimeError("tofu repository offline")

    def create_run(
        self,
        session_id,
        stage,
        attempt=1,
        status="running",
        exit_code=None,
        duration_ms=None,
        diagnostics=None,
        stdout_ref=None,
    ):
        self._guard()
        run_id = f"run-{len(self.created) + 1}"
        self.created.append(
            {
                "session_id": session_id,
                "stage": stage,
                "attempt": attempt,
                "status": status,
            }
        )
        self.rows.append(
            {
                "id": run_id,
                "stage": stage,
                "attempt": attempt,
                "status": status,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "diagnostics_json": json.dumps(diagnostics) if diagnostics else None,
                "created_at": f"2026-01-01T00:00:{len(self.rows):02d}Z",
            }
        )
        return {"id": run_id, "created_at": self.rows[-1]["created_at"]}

    def finish_run(
        self,
        run_id,
        status,
        exit_code=None,
        duration_ms=None,
        diagnostics=None,
        stdout_ref=None,
    ):
        self._guard()
        self.finished.append({"run_id": run_id, "status": status})
        for row in self.rows:
            if str(row["id"]) == str(run_id):
                row.update(
                    {
                        "status": status,
                        "exit_code": exit_code,
                        "duration_ms": duration_ms,
                        "diagnostics_json": (
                            json.dumps(diagnostics) if diagnostics else row["diagnostics_json"]
                        ),
                    }
                )
        return True

    def list_runs(self, session_id, stage=None, limit=100):
        self._guard()
        rows = [r for r in self.rows if stage is None or r["stage"] == stage]
        return rows[:limit]


class SeqClock:
    """Deterministic clock shim so snapshot names sort strictly chronologically."""

    def __init__(self, real_time=time):
        self._real = real_time
        self.tick = 0

    def gmtime(self, t=None):
        return self._real.gmtime(1_700_000_000 + self.tick)

    def strftime(self, fmt, st=None):  # noqa: ARG002 - struct_time intentionally ignored
        stamp = self._real.strftime(fmt, self.gmtime())
        self.tick += 1
        return stamp


def _write_meta(workspace_root: Path, session_id: str, meta: dict) -> Path:
    sess = workspace_root / session_id
    sess.mkdir(parents=True, exist_ok=True)
    (sess / tofu_mod.META_FILENAME).write_text(json.dumps(meta), encoding="utf-8")
    return sess


def _snapshot_root(tmp_path: Path, session_id: str = "sess1") -> Path:
    return tmp_path / tofu_mod.SNAPSHOT_DIRNAME / session_id


def _manifest(snapshot_name: str, tmp_path: Path, session_id: str = "sess1") -> dict:
    path = _snapshot_root(tmp_path, session_id) / snapshot_name / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _prepare_snapshot(env) -> str:
    """Seed a BROKEN main.tf, then run fmt with a FIXED upload.

    Returns the snapshot name reported by the stage response; the snapshot must
    hold the PRE-flush ("BROKEN") state while the sandbox ends up "FIXED".
    """
    (env.tmp_path / "sess1" / "main.tf").write_text("BROKEN", encoding="utf-8")
    resp = env.client.post(
        "/api/tofu/sess1/fmt",
        json={"files": [{"path": "main.tf", "content": "FIXED"}], "attempt": 1},
    )
    assert resp.status_code == 200, resp.text
    name = resp.json()["snapshot"]
    assert isinstance(name, str) and name
    return name


# ---------------------------------------------------------------------------
# fixture factory
# ---------------------------------------------------------------------------


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    """Build an authenticated TestClient wired to doubles."""

    def _make(user=None, adapter=None, allowed=True, repo=None):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        cache_clear = getattr(tofu_mod.get_runner, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()
        _write_meta(tmp_path, "sess1", {"user_id": OWNER_UID, "project_id": "proj-1"})

        runner = FakeRunner(tmp_path)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)

        stage_limiter = StubLimiter(allowed=allowed)
        status_limiter = StubLimiter(allowed=True)
        monkeypatch.setattr(tofu_mod, "stage_limiter", stage_limiter)
        monkeypatch.setattr(tofu_mod, "status_limiter", status_limiter)

        # Adapter double shared by routers.tofu (auditing) and
        # utils.workspace_security (RBAC lookups).
        adapter = adapter if adapter is not None else AuditAdapter()
        provider_double = SimpleNamespace(adapter=adapter)
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        monkeypatch.setattr(ws_mod, "db_provider", provider_double)

        # The router imports get_tofu_repository INSIDE its helpers precisely so
        # this module attribute can be swapped here.
        repo = repo if repo is not None else StubTofuRepository()
        monkeypatch.setattr(
            tofu_repo_mod, "get_tofu_repository", lambda: repo
        )
        tofu_mod._last_results.clear()

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(user or DEFAULT_USER)
        client = TestClient(app)
        return SimpleNamespace(
            client=client,
            tmp_path=tmp_path,
            runner=runner,
            adapter=adapter,
            repo=repo,
            stage_limiter=stage_limiter,
            status_limiter=status_limiter,
        )

    return _make


# ---------------------------------------------------------------------------
# Feature 1 — pre-stage snapshots
# ---------------------------------------------------------------------------


def test_stage_captures_pre_flush_snapshot(make_client):
    env = make_client()
    name = _prepare_snapshot(env)

    snap_dir = _snapshot_root(env.tmp_path) / name
    assert snap_dir.is_dir()
    assert (snap_dir / "main.tf").read_text(encoding="utf-8") == "BROKEN"

    manifest = _manifest(name, env.tmp_path)
    assert manifest["session_id"] == "sess1"
    assert manifest["stage"] == "fmt"
    assert manifest["attempt"] == 1
    assert manifest["files"] == ["main.tf"]
    assert manifest["skipped_large"] == []
    assert manifest["truncated"] is False
    assert manifest["created_at"].endswith("Z")

    # The live sandbox carries the freshly flushed (post-snapshot) content.
    assert (env.tmp_path / "sess1" / "main.tf").read_text(encoding="utf-8") == "FIXED"


def test_snapshot_capture_explosion_is_non_fatal(make_client, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("snapshot disk exploded")

    monkeypatch.setattr(tofu_mod, "_capture_snapshot", boom)
    env = make_client()

    resp = env.client.post("/api/tofu/sess1/fmt", json={})
    assert resp.status_code == 200
    assert resp.json()["snapshot"] is None
    assert resp.json()["ok"] is True
    assert env.runner.calls == [{"session_id": "sess1", "command": "fmt", "attempt": 1}]


def test_snapshot_only_captures_visible_tf_files(make_client):
    env = make_client()
    sess = env.tmp_path / "sess1"
    (sess / "notes.txt").write_text("irrelevant", encoding="utf-8")
    (sess / ".secret.tf").write_text("hidden", encoding="utf-8")
    (sess / "modules").mkdir()
    (sess / "modules" / "vars.tfvars").write_text("region = \"eu\"", encoding="utf-8")
    (sess / "huge.tf").write_text(
        "z" * (tofu_mod.SNAPSHOT_MAX_FILE_BYTES + 1), encoding="utf-8"
    )

    resp = env.client.post("/api/tofu/sess1/validate", json={})
    assert resp.status_code == 200
    name = resp.json()["snapshot"]
    assert name

    manifest = _manifest(name, env.tmp_path)
    assert manifest["files"] == ["modules/vars.tfvars"]
    assert manifest["skipped_large"] == ["huge.tf"]

    snap_dir = _snapshot_root(env.tmp_path) / name
    assert not (snap_dir / "notes.txt").exists()
    assert not (snap_dir / ".secret.tf").exists()
    assert not (snap_dir / "huge.tf").exists()
    assert (snap_dir / "modules" / "vars.tfvars").is_file()


def test_snapshot_marks_truncation_when_over_the_file_cap(make_client):
    env = make_client()
    sess = env.tmp_path / "sess1"
    for i in range(tofu_mod.SNAPSHOT_MAX_FILES + 5):
        (sess / f"f{i:04d}.tf").write_text("", encoding="utf-8")

    resp = env.client.post("/api/tofu/sess1/fmt", json={})
    assert resp.status_code == 200
    manifest = _manifest(resp.json()["snapshot"], env.tmp_path)
    assert manifest["truncated"] is True
    assert len(manifest["files"]) == tofu_mod.SNAPSHOT_MAX_FILES


def test_snapshot_retention_garbage_collects_oldest(make_client, monkeypatch):
    monkeypatch.setattr(tofu_mod, "time", SeqClock())
    env = make_client()
    (env.tmp_path / "sess1" / "main.tf").write_text("x = 1\n", encoding="utf-8")

    names = []
    for _ in range(12):
        resp = env.client.post("/api/tofu/sess1/fmt", json={})
        assert resp.status_code == 200
        name = resp.json()["snapshot"]
        assert name
        names.append(name)
    assert len(set(names)) == 12  # uuid suffix guarantees uniqueness

    on_disk = sorted(p.name for p in _snapshot_root(env.tmp_path).iterdir())
    assert len(on_disk) <= tofu_mod.SNAPSHOT_KEEP
    assert names[0] not in on_disk  # oldest evicted
    assert names[-1] in on_disk  # newest retained

    body = env.client.get("/api/tofu/sess1/status").json()
    assert len(body["snapshots"]) <= tofu_mod.SNAPSHOT_LIST_LIMIT


# ---------------------------------------------------------------------------
# Feature 4 — revert
# ---------------------------------------------------------------------------


def test_revert_restores_snapshot_and_audits(make_client):
    env = make_client()
    name = _prepare_snapshot(env)
    assert (env.tmp_path / "sess1" / "main.tf").read_text(encoding="utf-8") == "FIXED"

    resp = env.client.post("/api/tofu/sess1/revert", json={"snapshot": name})
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess1"
    assert body["snapshot"] == name
    assert body["restored"] == 1
    assert body["files"] == ["main.tf"]
    assert body["skipped"] == []
    assert (env.tmp_path / "sess1" / "main.tf").read_text(encoding="utf-8") == "BROKEN"

    assert env.stage_limiter.endpoints[-1] == "tofu_revert"
    actions = [c["log"]["action"] for c in env.adapter.audit_calls]
    assert actions == ["tofu.fmt", "tofu.revert"]  # stage run + the revert itself
    entry = env.adapter.audit_calls[-1]["log"]
    assert entry["resource_type"] == "tofu_session"
    assert entry["resource_id"] == "sess1"
    assert entry["details"]["stage"] == "revert"
    assert entry["details"]["files_saved"] == 1


def test_revert_rejects_unknown_and_malformed_snapshot_names(make_client):
    env = make_client()
    name = _prepare_snapshot(env)

    # Unknown but well-formed name -> 404.
    missing = env.client.post("/api/tofu/sess1/revert", json={"snapshot": "nope-nope"})
    assert missing.status_code == 404
    assert "snapshot" in missing.text.lower()

    # Existing dir without a manifest -> 404 as well.
    (_snapshot_root(env.tmp_path) / "bare-dir").mkdir(parents=True)
    assert (
        env.client.post("/api/tofu/sess1/revert", json={"snapshot": "bare-dir"}).status_code
        == 404
    )

    # Traversal / dotted / illegal characters -> 400 before any filesystem work.
    for bad in ("..", ".", "...", "a/../b", "bad name!", "ünïcode"):
        resp = env.client.post("/api/tofu/sess1/revert", json={"snapshot": bad})
        assert resp.status_code == 400, bad
        assert "invalid snapshot name" in resp.text.lower()

    # Empty string trips the pydantic bounds first.
    assert env.client.post("/api/tofu/sess1/revert", json={"snapshot": ""}).status_code == 422

    # Nothing was disturbed by the rejected calls.
    assert (env.tmp_path / "sess1" / "main.tf").read_text(encoding="utf-8") == "FIXED"
    assert (_snapshot_root(env.tmp_path) / name).is_dir()


def test_revert_is_not_swallowed_by_the_stage_route(make_client):
    env = make_client()
    paths = [getattr(route, "path", "") for route in tofu_mod.router.routes]
    stage_index = paths.index("/api/tofu/{session_id}/{stage}")
    for literal in (
        "/api/tofu/{session_id}/revert",
        "/api/tofu/{session_id}/file/{file_path:path}",
        "/api/tofu/{session_id}/snapshots/{snapshot_name}/files",
    ):
        assert literal in paths
        assert paths.index(literal) < stage_index  # registration order matters

    # Genuinely unknown stages still 400 through the stage route.
    resp = env.client.post("/api/tofu/sess1/teleport", json={})
    assert resp.status_code == 400
    assert "teleport" in resp.text
    assert env.runner.calls == []


def test_revert_respects_the_stage_quota(make_client):
    env = make_client(allowed=False)
    resp = env.client.post("/api/tofu/sess1/revert", json={"snapshot": "whatever"})
    assert resp.status_code == 429
    assert "too many" in resp.text.lower()
    assert env.stage_limiter.endpoints == ["tofu_revert"]


# ---------------------------------------------------------------------------
# Features 2 + 3 — run persistence and status additions
# ---------------------------------------------------------------------------


def test_status_exposes_run_history_and_snapshots(make_client):
    repo = StubTofuRepository(
        rows=[
            {
                "id": "run-old",
                "stage": "fmt",
                "attempt": 1,
                "status": "success",
                "exit_code": 0,
                "duration_ms": 3,
                "diagnostics_json": "[]",
                "created_at": "2026-01-01T00:00:00Z",
            },
            {
                "id": "run-new",
                "stage": "validate",
                "attempt": 2,
                "status": "failed",
                "exit_code": 1,
                "duration_ms": 9,
                "diagnostics_json": '[{"message": "undeclared variable"}]',
                "created_at": "2026-01-02T00:00:00Z",
            },
            {
                "id": "run-corrupt",
                "stage": "plan",
                "attempt": 1,
                "status": "failed",
                "exit_code": 1,
                "duration_ms": 4,
                "diagnostics_json": "{not-json",
                "created_at": "2026-01-03T00:00:00Z",
            },
        ]
    )
    env = make_client(repo=repo)

    body = env.client.get("/api/tofu/sess1/status").json()
    runs = body["runs"]
    assert [r["id"] for r in runs] == ["run-corrupt", "run-new", "run-old"]  # newest first
    assert runs[0]["stage"] == "plan"
    assert runs[0]["diagnostics_count"] == 0  # unparsable payload counts as zero
    assert runs[1]["stage"] == "validate"
    assert runs[1]["diagnostics_count"] == 1
    assert runs[1]["status"] == "failed" and runs[1]["exit_code"] == 1
    assert runs[2]["created_at"] == "2026-01-01T00:00:00Z"
    assert body["snapshots"] == []

    name = _prepare_snapshot(env)

    # Junk snapshot dirs (no / broken manifest) must be invisible to the index.
    (_snapshot_root(env.tmp_path) / "junk-nomanifest").mkdir(parents=True)
    broken = _snapshot_root(env.tmp_path) / "junk-brokenmanifest"
    broken.mkdir(parents=True)
    (broken / "manifest.json").write_text("{not-json", encoding="utf-8")

    body = env.client.get("/api/tofu/sess1/status").json()
    assert [s["name"] for s in body["snapshots"]] == [name]
    # The stage run itself was persisted (start + finish) …
    assert repo.created[0]["status"] == "running"
    assert repo.finished[0]["status"] == "success"
    assert body["runs"][0]["stage"] == "fmt"
    # … and the snapshot shows up in the filesystem-derived index.
    entry = next(s for s in body["snapshots"] if s["name"] == name)
    assert entry["stage"] == "fmt"
    assert entry["attempt"] == 1
    assert entry["file_count"] == 1
    assert entry["created_at"].endswith("Z")


def test_persistence_failures_never_touch_the_http_answer(make_client):
    env = make_client(repo=StubTofuRepository(explode=True))

    resp = env.client.post("/api/tofu/sess1/fmt", json={})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["exit_code"] == 0

    body = env.client.get("/api/tofu/sess1/status").json()
    assert body["runs"] == []  # degraded, but still 200 overall


# ---------------------------------------------------------------------------
# Feature 4 — readers
# ---------------------------------------------------------------------------


def test_file_endpoint_reads_sandbox_files(make_client):
    env = make_client()
    _prepare_snapshot(env)

    resp = env.client.get("/api/tofu/sess1/file/main.tf")
    assert resp.status_code == 200
    assert resp.text == "FIXED"
    assert resp.headers["content-type"].startswith("text/plain")
    assert "charset=utf-8" in resp.headers["content-type"]

    assert env.client.get("/api/tofu/sess1/file/absent.tf").status_code == 404

    # Percent-encoded traversal reaches the handler decoded and is rejected.
    evil = env.client.get("/api/tofu/sess1/file/%2e%2e/evil.tf")
    assert evil.status_code == 400
    escaped = env.client.get("/api/tofu/sess1/file/%2e%2e%2f%2e%2e%2fetc%2fpasswd")
    assert escaped.status_code == 400
    with pytest.raises(HTTPException) as excinfo:
        validate_path("../evil")
    assert excinfo.value.status_code == 400

    huge = env.tmp_path / "sess1" / "huge.tf"
    huge.write_text("y" * (tofu_mod.MAX_FILE_READ_BYTES + 1), encoding="utf-8")
    assert env.client.get("/api/tofu/sess1/file/huge.tf").status_code == 413


def test_snapshot_files_endpoint_powers_the_diff_ui(make_client):
    env = make_client()
    name = _prepare_snapshot(env)

    resp = env.client.get(f"/api/tofu/sess1/snapshots/{name}/files")
    assert resp.status_code == 200
    body = resp.json()
    assert body["snapshot"] == name
    assert body["stage"] == "fmt"
    assert body["attempt"] == 1
    assert body["created_at"].endswith("Z")
    assert body["files"] == [{"path": "main.tf", "content": "BROKEN"}]
    assert body["truncated"] is False
    assert env.status_limiter.endpoints == ["tofu_snapshot_read"]

    assert env.client.get("/api/tofu/sess1/snapshots/ghost/files").status_code == 404
    for bad in ("%2e%2e", "%2e", "bad%20name"):
        resp = env.client.get(f"/api/tofu/sess1/snapshots/{bad}/files")
        assert resp.status_code == 400, bad
    # Encoded separators are rejected outright (either 400 or unrouted 404).
    for sneaky in ("a%2f..%2fb", "%2e%2e%2f%2e%2e"):
        resp = env.client.get(f"/api/tofu/sess1/snapshots/{sneaky}/files")
        assert resp.status_code in (400, 404), sneaky


# ---------------------------------------------------------------------------
# authorization
# ---------------------------------------------------------------------------


def test_foreign_user_is_locked_out_of_every_new_endpoint(make_client):
    owner = make_client()
    name = _prepare_snapshot(owner)

    intruder = make_client(user=MALORY_USER)  # shares tmp_path, meta says alice
    assert (
        intruder.client.post("/api/tofu/sess1/revert", json={"snapshot": name}).status_code
        == 403
    )
    assert intruder.client.get("/api/tofu/sess1/file/main.tf").status_code == 403
    assert (
        intruder.client.get(f"/api/tofu/sess1/snapshots/{name}/files").status_code == 403
    )
    assert intruder.client.get("/api/tofu/sess1/status").status_code == 403
    # The attempted revert left the sandbox untouched.
    assert (owner.tmp_path / "sess1" / "main.tf").read_text(encoding="utf-8") == "FIXED"


# ---------------------------------------------------------------------------
# response schema (backwards compatible + additive)
# ---------------------------------------------------------------------------


def test_stage_response_schema_stays_superset(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/sess1/fmt", json={"attempt": 3})
    assert resp.status_code == 200
    body = resp.json()
    assert REQUIRED_STAGE_KEYS.issubset(body.keys())
    assert body["session_id"] == "sess1"
    assert body["files_saved"] == 0
    assert body["attempt"] == 3
    assert body["stage"] == "fmt"
    # New, nullable correlation key for the UI.
    assert "snapshot" in body
    assert body["snapshot"] is None  # no .tf/*.tfvars file existed yet
