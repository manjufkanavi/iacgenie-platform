# SPDX-License-Identifier: MPL-2.0
"""F6.4 adoption-flow tests — no forge, no tofu, no DB, no MinIO.

Doubling strategy CLONED from ``tests/unit/test_import_generate.py``: a STRICT
fake adapter that recognises every statement the service AND the router issue by
a distinctive substring (anything else raises ``AssertionError`` — a query that
grows without being taught here must fail loudly), a scripted fake runner, and a
recording fake forge patched onto :mod:`services.gitea_client` by MONKEYPATCH.
The seams swapped are exactly the ones production uses:
``import_adopt.default_runner_factory`` / ``default_versions_service`` and the
``services.gitea_client`` verbs / ``services.state_backend`` predicates, all
resolved by attribute lookup at CALL time.

Filesystem is real but TEMPORARY: ``WORKSPACE_ROOT`` and
``IMPORT_ARTIFACT_ROOT`` point into ``tmp_path``, so the workspace-materialisation
and run-dir-collection phases are exercised for real rather than asserted about.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_import_adopt.py -q
"""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.import_adopt as adopt_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import gitea_client as gitea_mod  # noqa: E402
from services import import_adopt as svc  # noqa: E402
from services import import_lint as lint  # noqa: E402
from services import state_backend as sb_mod  # noqa: E402

OWNER = {"uid": "uid-owner", "email": "owner@example.com"}
MEMBER = {"uid": "uid-member", "email": "member@example.com"}

SESSION_ID = "sess-abcdef01-2222"
PROJECT = "proj-1"
REGION = "us-east-1"
REPO_SLUG = "acme/iacgenie-monolith"
BRANCH = f"iacgenie/import-{SESSION_ID.replace('-', '')[:8]}"

PROVIDERS_TF = '''# IaCGenie F6.3 — generated workspace skeleton.
terraform {
  required_version = ">= 1.5.0"
}

provider "aws" {
  region = "us-east-1"
}
'''

GENERATED_TF = '''resource "aws_s3_bucket" "imp_site" {
  bucket = "iac-site"
}

resource "aws_iam_role" "imp_web" {
  name = "web"
}
'''

#: Imports-only file: after the strip wave it holds NOTHING, so the adoption
#: must DELETE it rather than commit an empty husk.
IMPORTS_TF = '''import {
  to = aws_s3_bucket.imp_site
  id = "iac-site"
}

import {
  to = aws_iam_role.imp_web
  id = "web"
}
'''

#: Same blocks, but with the generator's header comments — the stripped result
#: still has content, so the file must be REWRITTEN instead.
COMMENTED_IMPORTS_TF = (
    "# IaCGenie F6.3 — declarative import blocks for the selected inventory.\n" + IMPORTS_TF
)


def _run(coro):
    return asyncio.run(coro)


#: Sentinels: ``None`` is a LEGAL value for these knobs (no session row, an
#: unreadable repository), so the fixture needs something else for "not passed".
class _Sentinel:
    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<default>"


_DEFAULT = _Sentinel()
_OMIT = _Sentinel()

DEFAULT_SESSION: Dict[str, Any] = {
    "id": SESSION_ID,
    "project_id": PROJECT,
    "status": "review_ready",
    "region": REGION,
    "cloud": "aws",
    "cloud_account_ref": "cred-1",
}


# ---------------------------------------------------------------------------
# Scripted runner (stands in for TofuRunner / OpenTofu)
# ---------------------------------------------------------------------------


class FakeStageResult:
    def __init__(self, stage: str, ok: bool, stderr: str = "") -> None:
        self.stage = stage
        self.ok = ok
        self.stderr_tail = stderr
        self.stdout_tail = ""
        self.exit_code = 0 if ok else 1


class FakeRunner:
    """Records every stage call; answers from a scripted outcome map."""

    def __init__(self, outcomes: Optional[Dict[str, FakeStageResult]] = None) -> None:
        self.outcomes = outcomes or {}
        self.calls: List[tuple] = []

    async def run(self, session_id: str, command: str, *_args, **_kwargs):
        self.calls.append((session_id, command))
        scripted = self.outcomes.get(command)
        if scripted is not None:
            return scripted
        return FakeStageResult(command, True)


# ---------------------------------------------------------------------------
# Recording forge (stands in for services.gitea_client's verbs)
# ---------------------------------------------------------------------------


class FakeForge:
    def __init__(
        self,
        *,
        default_branch: str = "main",
        branch_present: Optional[bool] = False,
        repo_info: Any = None,
        shas: Optional[Dict[str, str]] = None,
        refuse_puts: tuple = (),
        refuse_deletes: bool = False,
        readable: bool = True,
    ) -> None:
        self.default_branch = default_branch
        self.branch_present = branch_present
        self.repo_info = repo_info if repo_info is not None else {"default_branch": default_branch}
        self.readable = readable
        self.shas = shas or {}
        self.refuse_puts = refuse_puts
        self.refuse_deletes = refuse_deletes
        self.repo_calls: List[str] = []
        self.branch_calls: List[tuple] = []
        self.sha_calls: List[tuple] = []
        self.puts: List[Dict[str, Any]] = []
        self.deletes: List[Dict[str, Any]] = []

    async def get_repo(self, repo: str):
        self.repo_calls.append(repo)
        return self.repo_info if self.readable else None

    async def branch_exists(self, repo: str, branch: str):
        self.branch_calls.append((repo, branch))
        return self.branch_present

    async def file_sha(self, repo: str, ref: str, path: str):
        self.sha_calls.append((repo, ref, path))
        return self.shas.get(path)

    async def put_file(self, repo, branch, path, content, message, *, new_branch=None, sha=None):
        self.puts.append(
            {
                "repo": repo,
                "branch": branch,
                "path": path,
                "content": content,
                "message": message,
                "new_branch": new_branch,
                "sha": sha,
            }
        )
        return path not in self.refuse_puts

    async def delete_file(self, repo, branch, path, sha, message):
        self.deletes.append(
            {"repo": repo, "branch": branch, "path": path, "sha": sha, "message": message}
        )
        return not self.refuse_deletes


# ---------------------------------------------------------------------------
# Fake state-version ledger
# ---------------------------------------------------------------------------


class FakeVersions:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.snapshots: List[Dict[str, Any]] = []

    async def capture_snapshot(self, **kwargs):
        self.snapshots.append(dict(kwargs))
        if self.fail:
            raise RuntimeError("snapshot service exploded")
        return {"id": f"sv-{len(self.snapshots)}"}


# ---------------------------------------------------------------------------
# STRICT fake adapter (in-memory tables the service's SQL demands)
# ---------------------------------------------------------------------------


class FakeAdapter:
    """Routes on TABLE NAMES inside the statement, screaming about anything else."""

    def __init__(
        self,
        *,
        session: Optional[Dict[str, Any]] = None,
        artifacts: Optional[List[Dict[str, Any]]] = None,
        repos: Optional[List[Dict[str, Any]]] = None,
        monitoring: Optional[List[Dict[str, Any]]] = None,
        role_probe: str = "owner",
    ) -> None:
        self.session = session
        self.artifacts = list(artifacts or [])
        self.repos = list(repos or [])
        self.monitoring = list(monitoring or [])
        self.adoptions: List[Dict[str, Any]] = []
        self.role_probe = role_probe
        self.writes: List[Dict[str, Any]] = []
        self.queries: List[Dict[str, Any]] = []
        self.status_updates: List[str] = []
        self.audits: List[Dict[str, Any]] = []

    # -- adapter verbs ------------------------------------------------------
    async def execute_query(self, sql: str, params: Dict[str, Any]):
        return self._route(sql, params, write=False)

    async def execute_command(self, sql: str, params: Dict[str, Any]):
        return self._route(sql, params, write=True)

    # -- RBAC probes (duck-typed attributes, not SQL) -----------------------
    async def get_project(self, uid: str, project_id: str):
        if self.role_probe == "owner":
            return {"id": project_id}
        return None

    async def list_team_members(self, uid: str, project_id: str):
        if self.role_probe == "member":
            return [{"user_id": "uid-member", "role": "member", "email": MEMBER["email"]}]
        return []

    async def create_audit_log(self, user_id: str, payload: Dict[str, Any]):
        self.audits.append({"user_id": user_id, **payload})
        return {"id": f"audit-{len(self.audits)}"}

    # -- routing ------------------------------------------------------------
    def _route(self, sql: str, params: Dict[str, Any], *, write: bool):
        if write:
            self.writes.append({"sql": sql, "params": dict(params)})
            return self._mutate(sql, params)
        self.queries.append({"sql": sql, "params": dict(params)})
        if "FROM import_sessions WHERE id" in sql:
            return [dict(self.session)] if self.session else []
        if "FROM import_artifacts" in sql:
            return [dict(row) for row in self.artifacts]
        if "FROM git_repositories" in sql:
            return [dict(row) for row in self.repos]
        if "FROM monitoring_schedules" in sql:
            return [dict(row) for row in self.monitoring]
        if "FROM import_adoptions WHERE id" in sql:
            return [dict(row) for row in self.adoptions if row["id"] == params.get("id")]
        if "FROM import_adoptions" in sql:
            return [dict(row) for row in self.adoptions if row["session_id"] == params.get("sid")]
        raise AssertionError(f"FakeAdapter met an untaught statement: {sql!r}")

    def _mutate(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        if "UPDATE import_sessions SET status" in sql:
            self.status_updates.append(str(params.get("status")))
            if self.session is not None:
                self.session["status"] = params.get("status")
            return []
        if "INSERT INTO import_adoptions" in sql:
            self.adoptions.append(
                {
                    "id": params["id"],
                    "session_id": params["session_id"],
                    "project_id": params["project_id"],
                    "status": params["status"],
                    "repo_ref": params["repo_ref"],
                    "branch": params["branch"],
                    "repo_committed": params["repo_committed"],
                    "commits_json": params["commits_json"],
                    "guards_json": params["guards_json"],
                    "guard_report_json": None,
                    "stripped_json": None,
                    "drift_baseline_json": None,
                    "state_key": None,
                    "workspace_id": None,
                    "state_version_before": None,
                    "state_version_after": None,
                    "errors": params["errors"],
                    "created_by": params["created_by"],
                    "created_at": params["created_at"],
                    "updated_at": None,
                }
            )
            return []
        if "UPDATE import_adoptions" in sql and "guard_report_json" in sql:
            row = next(r for r in self.adoptions if r["id"] == params["id"])
            row.update(
                {
                    "status": params["status"],
                    "state_version_before": params["state_version_before"],
                    "state_version_after": params["state_version_after"],
                    "state_key": params["state_key"],
                    "workspace_id": params["workspace_id"],
                    "repo_committed": params["repo_committed"],
                    "commits_json": params["commits_json"],
                    "guards_json": params["guards_json"],
                    "guard_report_json": params["guard_report_json"],
                    "stripped_json": params["stripped_json"],
                    "drift_baseline_json": params["drift_baseline_json"],
                    "errors": params["errors"],
                    "updated_at": params["updated_at"],
                }
            )
            return []
        if "UPDATE import_adoptions" in sql:
            row = next(r for r in self.adoptions if r["id"] == params["id"])
            row["status"] = params["status"]
            row["errors"] = params["errors"]
            row["updated_at"] = params["updated_at"]
            return []
        if "INSERT INTO monitoring_schedules" in sql:
            self.monitoring.append(
                {"id": params["id"], "project_id": params["pid"], "cadence_hours": 24}
            )
            return []
        raise AssertionError(f"FakeAdapter met an untaught WRITE: {sql!r}")

    # -- conveniences used by assertions -----------------------------------
    @property
    def adoption(self) -> Dict[str, Any]:
        assert len(self.adoptions) == 1, self.adoptions
        return self.adoptions[0]

    def writes_matching(self, fragment: str) -> List[Dict[str, Any]]:
        return [w for w in self.writes if fragment in w["sql"]]


# ---------------------------------------------------------------------------
# World assembly (fixtures on disk + every seam patched)
# ---------------------------------------------------------------------------


class World:
    def __init__(self, **kwargs: Any) -> None:
        self.adapter: FakeAdapter = kwargs["adapter"]
        self.forge: FakeForge = kwargs["forge"]
        self.runner: FakeRunner = kwargs["runner"]
        self.versions: FakeVersions = kwargs["versions"]
        self.run_dir: Path = kwargs["run_dir"]
        self.sandboxes: Path = kwargs["sandboxes"]
        self.artifact_root: Path = kwargs["artifact_root"]

    def workspace(self, adoption_id: str) -> Path:
        return self.sandboxes / adoption_id


def _make_world(
    tmp_path: Path,
    monkeypatch,
    *,
    imports_content: str = IMPORTS_TF,
    session: Any = _DEFAULT,
    artifacts: Optional[List[Dict[str, Any]]] = None,
    repos: Optional[List[Dict[str, Any]]] = None,
    monitoring: Optional[List[Dict[str, Any]]] = None,
    runner_outcomes: Optional[Dict[str, FakeStageResult]] = None,
    forge_kwargs: Optional[Dict[str, Any]] = None,
    versions_fail: bool = False,
    repo_readable: bool = True,
    role_probe: str = "owner",
    gitea_configured: bool = True,
    state_enabled: bool = True,
    state_credentials: Optional[Dict[str, str]] = None,
) -> World:
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir(parents=True, exist_ok=True)
    sandboxes = tmp_path / "sandboxes"
    sandboxes.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("IMPORT_ARTIFACT_ROOT", str(artifact_root))
    monkeypatch.setenv("WORKSPACE_ROOT", str(sandboxes))

    run_dir = artifact_root / SESSION_ID / "run-demo" / "workspace"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "providers.tf").write_text(PROVIDERS_TF, encoding="utf-8")
    (run_dir / "imports.tf").write_text(imports_content, encoding="utf-8")
    (run_dir / "generated.tf").write_text(GENERATED_TF, encoding="utf-8")
    report_dir = run_dir.parent / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "report.json").write_text(
        json.dumps({"tool": "iacgenie-scan-converge", "status": "residual"}), encoding="utf-8"
    )

    def locator(name: str) -> str:
        return f"{SESSION_ID}/run-demo/workspace/{name}"

    default_artifacts: List[Dict[str, Any]] = [
        {
            "id": "art-providers",
            "session_id": SESSION_ID,
            "kind": "skeleton",
            "name": "providers.tf",
            "storage": "fs",
            "locator": locator("providers.tf"),
            "size_bytes": len(PROVIDERS_TF),
            "sha256": "0" * 64,
            "meta_json": None,
            "created_at": "2026-12-10T00:00:00",
        },
        {
            "id": "art-imports",
            "session_id": SESSION_ID,
            "kind": "import_blocks",
            "name": "imports.tf",
            "storage": "fs",
            "locator": locator("imports.tf"),
            "size_bytes": len(imports_content),
            "sha256": "1" * 64,
            "meta_json": json.dumps({"importBlockCount": 2}),
            "created_at": "2026-12-10T00:00:01",
        },
        {
            "id": "art-report",
            "session_id": SESSION_ID,
            "kind": "report",
            "name": "report.json",
            "storage": "fs",
            "locator": f"{SESSION_ID}/run-demo/reports/report.json",
            "size_bytes": 10,
            "sha256": "2" * 64,
            "meta_json": json.dumps(
                {"convergence": "residual", "workspace": str(run_dir), "reportDir": str(report_dir)}
            ),
            "created_at": "2026-12-10T00:00:02",
        },
    ]

    # Sentinel dance: _DEFAULT means "use the reviewed-ready session", _OMIT
    # means "there is NO row at all" (the 404 scenario).
    if session is _DEFAULT:
        session_row: Optional[Dict[str, Any]] = dict(DEFAULT_SESSION)
    elif session is _OMIT:
        session_row = None
    else:
        session_row = dict(session)

    adapter = FakeAdapter(
        session=session_row,
        artifacts=default_artifacts if artifacts is None else artifacts,
        repos=repos
        if repos is not None
        else [
            {
                "id": "repo-1",
                "name": "iacgenie-monolith",
                "provider": "gitea",
                "url": "https://git.example.com/acme/iacgenie-monolith.git",
                "branch": "main",
            }
        ],
        monitoring=monitoring,
        role_probe=role_probe,
    )

    forge = FakeForge(readable=repo_readable, **(forge_kwargs or {}))
    runner = FakeRunner(runner_outcomes)
    versions = FakeVersions(fail=versions_fail)

    # -- seams: forge verbs, state backend, runner + versions factories -----
    monkeypatch.setattr(gitea_mod, "configured", lambda: gitea_configured)
    monkeypatch.setattr(gitea_mod, "_base_url", lambda: "https://git.example.com")
    for verb in ("get_repo", "branch_exists", "file_sha", "put_file", "delete_file"):
        monkeypatch.setattr(gitea_mod, verb, getattr(forge, verb))
    monkeypatch.setattr(sb_mod, "enabled", lambda: state_enabled)
    monkeypatch.setattr(
        sb_mod,
        "credential_overlay",
        lambda: dict(
            state_credentials
            if state_credentials is not None
            else {
                "AWS_ACCESS_KEY_ID": "minio-ak",
                "AWS_SECRET_ACCESS_KEY": "minio-sk",
                "AWS_REGION": "us-east-1",
            }
        ),
    )
    monkeypatch.setattr(
        sb_mod, "state_key", lambda pid, sid, prefix=None: f"iacgenie/states/{pid}/{sid}.tfstate"
    )
    monkeypatch.setattr(svc, "default_runner_factory", lambda: runner)
    monkeypatch.setattr(svc, "default_versions_service", lambda: versions)

    return World(
        adapter=adapter,
        forge=forge,
        runner=runner,
        versions=versions,
        run_dir=run_dir,
        sandboxes=sandboxes,
        artifact_root=artifact_root,
    )


def _adopt(world: World, **kwargs: Any):
    return _run(
        svc.run_adoption(
            world.adapter,
            session_id=kwargs.pop("session_id", SESSION_ID),
            user_id="uid-owner",
            user_email=OWNER["email"],
            **kwargs,
        )
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestHappyPath:
    def test_commits_guarded_files_creates_branch_and_imports_state(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch)
        result = _adopt(world)

        assert result["status"] == "adopted"
        assert result["repo_ref"] == REPO_SLUG
        assert result["branch"] == BRANCH
        assert result["repo_committed"] is True
        assert result["state_key"] == f"iacgenie/states/{PROJECT}/{result['id']}.tfstate"
        assert result["workspace_id"] == result["id"]

        # every generated file was pushed, GUARDED
        pushed = {entry["path"]: entry for entry in world.forge.puts}
        assert sorted(pushed) == ["generated.tf", "imports.tf", "providers.tf"]
        assert "prevent_destroy = true" in pushed["generated.tf"]["content"]
        assert "ignore_changes  = all" in pushed["generated.tf"]["content"]
        assert lint.ADOPTION_GUARD_COMMENT in pushed["generated.tf"]["content"]
        # the skeleton is untouched (it holds no resource blocks)
        assert pushed["providers.tf"]["content"] == PROVIDERS_TF

        # the FIRST write creates the branch; later writes are plain updates
        assert world.forge.puts[0]["new_branch"] == BRANCH
        assert all(entry["new_branch"] is None for entry in world.forge.puts[1:])
        assert world.forge.branch_calls == [(REPO_SLUG, BRANCH)]
        assert world.forge.repo_calls == [REPO_SLUG]

        # apply really ran, in the adoption workspace
        assert [cmd for _sid, cmd in world.runner.calls] == ["init", "apply"]
        assert {sid for sid, _cmd in world.runner.calls} == {result["id"]}
        assert (world.sandboxes / result["id"]).is_dir()

        # post-success strip: imports.tf held nothing else -> DELETED, F6.7 message
        assert world.forge.deletes[0]["path"] == "imports.tf"
        assert "F6.7" in world.forge.deletes[0]["message"]
        assert result["stripped"] == {
            "removedBlocks": 2,
            "strippedFiles": [],
            "deletedFiles": ["imports.tf"],
        }
        # first-wave messages name the feature
        assert all("(F6.4)" in entry["message"] for entry in result["commits"])
        assert [c["path"] for c in result["commits"]] == ["generated.tf", "imports.tf", "providers.tf"]

    def test_settles_the_ledger_row_and_the_session(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        _adopt(world)
        adapter = world.adapter

        assert adapter.status_updates == ["adopting", "adopted"]
        row = adapter.adoption
        assert row["status"] == "succeeded"
        assert json.loads(row["guards_json"]) == lint.GUARDS_POLICY
        assert json.loads(row["guard_report_json"])[0]["address"] == "aws_s3_bucket.imp_site"
        assert json.loads(row["commits_json"])[0]["path"] == "generated.tf"
        assert json.loads(row["errors"]) == []
        assert row["created_by"] == "uid-owner"
        assert row["repo_ref"] == REPO_SLUG

        # audit attempted on BOTH ends (started + succeeded), best effort
        actions = [entry["action"] for entry in adapter.audits]
        assert svc.ACTION_STARTED in actions and svc.ACTION_SUCCEEDED in actions
        started = next(e for e in adapter.audits if e["action"] == svc.ACTION_STARTED)
        assert started["details"]["skip_repo_commit"] is False

    def test_state_versions_bracket_the_apply(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        result = _adopt(world)

        assert result["state_version_before"] == "sv-1"
        assert result["state_version_after"] == "sv-2"
        before, after = world.versions.snapshots
        assert before["project_id"] == PROJECT and before["session_id"] is None
        assert before["triggered_by"] == "manual" and before["actor_uid"] == "uid-owner"
        assert after["session_id"] == result["id"]
        assert after["live_key"] == result["state_key"]

    def test_guard_report_lists_every_resource(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        result = _adopt(world)
        report = result["guard_report"]
        assert [v["address"] for v in report] == ["aws_s3_bucket.imp_site", "aws_iam_role.imp_web"]
        assert all(v["prevent_destroy"] and v["ignore_changes"] for v in report)

    def test_drift_schedule_inserted_when_absent(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        result = _adopt(world)
        assert result["drift_baseline"] == {"registered": True, "existed": False}
        inserts = world.adapter.writes_matching("INSERT INTO monitoring_schedules")
        assert len(inserts) == 1
        # ONLY identity columns: every other setting takes migration 021's default
        assert set(inserts[0]["params"]) == {"id", "pid", "created_at", "updated_at"}

    def test_drift_schedule_left_alone_when_present(self, tmp_path: Path, monkeypatch):
        world = _make_world(
            tmp_path, monkeypatch, monitoring=[{"id": "sched-1", "project_id": PROJECT}]
        )
        result = _adopt(world)
        assert result["drift_baseline"] == {"registered": True, "existed": True}
        assert world.adapter.writes_matching("INSERT INTO monitoring_schedules") == []

    def test_stripped_file_with_remaining_content_is_rewritten(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch, imports_content=COMMENTED_IMPORTS_TF)
        result = _adopt(world)
        assert world.forge.deletes == []
        assert result["stripped"]["strippedFiles"] == ["imports.tf"]
        rewrite = [e for e in world.forge.puts if e["message"] == svc.STRIP_MESSAGE]
        assert len(rewrite) == 1
        assert "import {" not in rewrite[0]["content"]
        assert "IaCGenie F6.3" in rewrite[0]["content"]  # the header comment survived
        # the rewrite owes the forge the CURRENT sha (optimistic concurrency)
        assert rewrite[0]["sha"] is None  # the fake never minted shas for it

    def test_existing_shas_travel_with_the_update_writes(self, tmp_path: Path, monkeypatch):
        world = _make_world(
            tmp_path, monkeypatch, forge_kwargs={"branch_present": True, "shas": {"generated.tf": "blob-1"}}
        )
        result = _adopt(world)
        generated = next(e for e in world.forge.puts if e["path"] == "generated.tf")
        assert generated["new_branch"] is None  # branch already existed
        assert generated["sha"] == "blob-1"
        assert result["commits"][0]["created"] is False


# ---------------------------------------------------------------------------
# Preconditions (structured refusals, never phantom progress)
# ---------------------------------------------------------------------------


class TestPreconditions:
    def test_missing_session_is_404(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, session=_OMIT)
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (404, "IMPORT_SESSION_NOT_FOUND")
        assert world.adapter.writes == []  # nothing was mutated

    def test_pending_session_is_409_not_adoptable(self, tmp_path: Path, monkeypatch):
        world = _make_world(
            tmp_path, monkeypatch, session={"id": SESSION_ID, "project_id": PROJECT, "status": "pending"}
        )
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert excinfo.value.http_status == 409
        assert excinfo.value.code == "SESSION_NOT_ADOPTABLE"
        assert "pending" in excinfo.value.message

    def test_already_adopted_session_says_so(self, tmp_path: Path, monkeypatch):
        world = _make_world(
            tmp_path, monkeypatch, session={"id": SESSION_ID, "project_id": PROJECT, "status": "adopted"}
        )
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert excinfo.value.code == "SESSION_NOT_ADOPTABLE"
        assert "already adopted" in excinfo.value.message

    def test_missing_generation_is_409(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, artifacts=[])
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (409, "GENERATION_REQUIRED")
        assert "generate" in excinfo.value.message

    def test_pruned_run_dir_is_409_expired(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        # retention ate the workspace but the artifact rows survived
        _rmtree(world.run_dir.parent.parent)
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (409, "GENERATED_CONFIG_EXPIRED")
        assert "pruned" in excinfo.value.message

    def test_run_dir_without_generated_config_is_expired(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        _rmtree(world.run_dir / "generated.tf")
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert excinfo.value.code == "GENERATED_CONFIG_EXPIRED"

    def test_unconfigured_forge_is_422(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, gitea_configured=False)
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (422, "GITEA_NOT_CONFIGURED")
        assert "skip_repo_commit" in excinfo.value.message

    def test_project_without_repository_row_is_422(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, repos=[])
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (422, "GIT_REPO_REQUIRED")

    def test_foreign_host_repository_prefers_the_configured_forge(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(
            tmp_path,
            monkeypatch,
            repos=[
                {"id": "gh", "name": "mirror", "provider": "github",
                 "url": "https://github.com/acme/mirror.git", "branch": "main"},
                {"id": "gf", "name": "iacgenie-monolith", "provider": "gitea",
                 "url": "https://git.example.com/acme/iacgenie-monolith.git", "branch": "main"},
            ],
        )
        result = _adopt(world)
        assert result["repo_ref"] == REPO_SLUG

    def test_unusable_repository_url_is_422_invalid(self, tmp_path: Path, monkeypatch):
        world = _make_world(
            tmp_path,
            monkeypatch,
            repos=[{"id": "r", "name": "solo", "provider": "gitea",
                    "url": "https://git.example.com/solo", "branch": "main"}],
        )
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (422, "GIT_REPO_INVALID_URL")

    def test_disabled_state_backend_is_503_and_touches_nothing(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch, state_enabled=False)
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (503, "STATE_BACKEND_DISABLED")
        # NO workspace, NO runner, and the session went back where it came from
        assert list(world.sandboxes.iterdir()) == []
        assert world.runner.calls == []
        assert world.adapter.status_updates == ["adopting", "review_ready"]

    def test_missing_minio_credentials_is_503(self, tmp_path: Path, monkeypatch):
        world = _make_world(
            tmp_path, monkeypatch, state_credentials={"AWS_ACCESS_KEY_ID": "", "AWS_SECRET_ACCESS_KEY": ""}
        )
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert excinfo.value.code == "STATE_BACKEND_DISABLED"
        assert world.runner.calls == []


# ---------------------------------------------------------------------------
# Failure containment
# ---------------------------------------------------------------------------


class TestFailures:
    def test_init_failure_restores_session_and_fails_the_row(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(
            tmp_path,
            monkeypatch,
            runner_outcomes={"init": FakeStageResult("init", False, "Error: provider missing")},
        )
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (502, "STATE_IMPORT_FAILED")
        assert "provider missing" in excinfo.value.message
        assert world.adapter.status_updates == ["adopting", "review_ready"]
        row = world.adapter.adoption
        assert row["status"] == "failed"
        ledger = json.loads(row["errors"])
        assert ledger[-1]["phase"] == "init"
        assert [cmd for _sid, cmd in world.runner.calls] == ["init"]  # apply never ran
        assert [e["action"] for e in world.adapter.audits][-1] == svc.ACTION_FAILED

    def test_apply_failure_keeps_the_committed_code(self, tmp_path: Path, monkeypatch):
        world = _make_world(
            tmp_path,
            monkeypatch,
            runner_outcomes={"apply": FakeStageResult("apply", False, "Error: cannot import")},
        )
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert excinfo.value.code == "STATE_IMPORT_FAILED"
        assert "cannot import" in excinfo.value.message
        # the migration branch KEEPS its code (a human inspects it) ...
        assert world.forge.puts
        assert world.forge.deletes == []  # ... so no strip wave ran
        assert world.adapter.status_updates == ["adopting", "review_ready"]
        assert json.loads(world.adapter.adoption["errors"])[-1]["phase"] == "apply"

    def test_forge_refusal_mid_wave_stops_before_any_engine_call(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch, forge_kwargs={"refuse_puts": ("imports.tf",)})
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (502, "ADOPT_REPO_FAILED")
        assert "imports.tf" in excinfo.value.message
        assert world.runner.calls == []
        assert world.adapter.status_updates == ["adopting", "review_ready"]

    def test_unreadable_repository_is_502(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, repo_readable=False)
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert (excinfo.value.http_status, excinfo.value.code) == (502, "ADOPT_REPO_FAILED")
        assert world.runner.calls == []

    def test_strip_failure_does_not_undo_a_success(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)

        async def exploding_delete(repo, branch, path, sha, message):
            raise RuntimeError("forge vanished mid-strip")

        monkeypatch.setattr(gitea_mod, "delete_file", exploding_delete)
        result = _adopt(world)
        assert result["status"] == "adopted"
        assert world.adapter.adoption["status"] == "succeeded"
        ledger = json.loads(world.adapter.adoption["errors"])
        assert any(entry["phase"] == "strip" for entry in ledger)

    def test_version_capture_fault_is_recorded_not_fatal(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, versions_fail=True)
        result = _adopt(world)
        assert result["status"] == "adopted"
        assert result["state_version_before"] is None
        assert result["state_version_after"] is None
        assert world.runner.calls  # the import still happened

    def test_unexpected_exception_becomes_an_internal_adoption_error(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch)

        def exploding_factory():
            raise RuntimeError("no tofu binary here")

        monkeypatch.setattr(svc, "default_runner_factory", exploding_factory)
        with pytest.raises(svc.AdoptError) as excinfo:
            _adopt(world)
        assert excinfo.value.http_status == 500
        assert excinfo.value.code == "ADOPTION_INTERNAL"
        assert world.adapter.status_updates == ["adopting", "review_ready"]
        assert world.adapter.adoption["status"] == "failed"


# ---------------------------------------------------------------------------
# Escape hatches + overrides
# ---------------------------------------------------------------------------


class TestEscapeHatches:
    def test_skip_repo_commit_imports_state_without_pushing(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch)
        result = _adopt(world, skip_repo_commit=True)
        assert result["repo_committed"] is False
        assert result["commits"] == []
        assert world.forge.puts == [] and world.forge.deletes == []
        assert [cmd for _sid, cmd in world.runner.calls] == ["init", "apply"]
        assert result["warnings"][0]["phase"] == "repo-commit"
        assert world.adapter.adoption["repo_committed"] is False

    def test_explicit_branch_and_repo_overrides_win(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        result = _adopt(world, branch="release/train-1", repo_ref="other/team-repo")
        assert result["repo_ref"] == "other/team-repo"
        assert result["branch"] == "release/train-1"
        assert all(entry["branch"] == "release/train-1" for entry in world.forge.puts)

    def test_unknown_branch_existence_retries_creation(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, forge_kwargs={"branch_present": None})
        result = _adopt(world)
        assert world.forge.puts[0]["new_branch"] == BRANCH
        assert result["warnings"][0]["note"].startswith("branch existence")

    def test_run_dir_found_by_mtime_scan_when_report_meta_is_gone(
        self, tmp_path: Path, monkeypatch
    ):
        """Fallback locator: no report row => scan run-* dirs newest-first."""
        world = _make_world(tmp_path, monkeypatch)
        # drop the report artifact AND its meta pointer, keep the files on disk
        world.adapter.artifacts = [
            row for row in world.adapter.artifacts if row["kind"] != "report"
        ]
        result = _adopt(world)
        assert result["status"] == "adopted"
        assert (world.sandboxes / result["id"] / "generated.tf").is_file()

    def test_unreadable_sibling_file_is_skipped_not_fatal(self, tmp_path: Path, monkeypatch):
        """One binary blob in the run dir must not cost a healthy adoption."""
        world = _make_world(tmp_path, monkeypatch)
        (world.run_dir / "corrupted.tf").write_bytes(b"\xff\xfe not utf-8")
        result = _adopt(world)
        assert result["status"] == "adopted"
        pushed = {entry["path"] for entry in world.forge.puts}
        assert "corrupted.tf" not in pushed
        assert "generated.tf" in pushed

    def test_workspace_carries_the_session_meta_the_runner_hook_reads(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch)
        result = _adopt(world)
        meta_path = world.sandboxes / result["id"] / ".iacgenie-tofu.json"
        assert meta_path.is_file()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["project_id"] == PROJECT
        assert meta["import_session_id"] == SESSION_ID
        assert meta["adoption_id"] == result["id"]
        assert meta["purpose"] == "brownfield-adoption"
        # the guarded config really is what landed in the workspace
        assert "prevent_destroy = true" in (
            world.sandboxes / result["id"] / "generated.tf"
        ).read_text(encoding="utf-8")

    def test_read_helpers_return_the_ledger(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        result = _adopt(world)
        fetched = _run(svc.get_adoption(world.adapter, result["id"]))
        assert fetched is not None
        assert fetched["id"] == result["id"]
        assert fetched["status"] == "succeeded"
        assert fetched["guards"] == lint.GUARDS_POLICY
        assert [row["id"] for row in _run(svc.list_adoptions(world.adapter, SESSION_ID))] == [
            result["id"]
        ]
        assert _run(svc.get_adoption(world.adapter, "nope")) is None


# ---------------------------------------------------------------------------
# Router face (confirm gate, RBAC, envelope, camelCase success)
# ---------------------------------------------------------------------------


def _make_client(adapter: FakeAdapter, user: Dict[str, Any]) -> TestClient:
    app = FastAPI()
    app.include_router(adopt_router_mod.router)

    async def _override_user():
        return user

    async def _override_adapter():
        return adapter

    app.dependency_overrides[verify_access_token] = _override_user
    app.dependency_overrides[adopt_router_mod.get_adopt_adapter] = _override_adapter
    return TestClient(app)


class TestRouter:
    def test_confirm_false_is_422(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch)
        client = _make_client(world.adapter, OWNER)
        response = client.post(f"/api/import/sessions/{SESSION_ID}/adopt", json={"confirm": False})
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["code"] == "ADOPT_CONFIRM_REQUIRED"
        assert detail["error"] == "ADOPT_CONFIRM_REQUIRED"
        assert world.runner.calls == []

    def test_member_cannot_adopt(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, role_probe="member")
        client = _make_client(world.adapter, MEMBER)
        response = client.post(
            f"/api/import/sessions/{SESSION_ID}/adopt", json={"confirm": True}
        )
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "IMPORT_MANAGER_REQUIRED"

    def test_unknown_session_is_404(self, tmp_path: Path, monkeypatch):
        world = _make_world(tmp_path, monkeypatch, session=_OMIT)
        client = _make_client(world.adapter, OWNER)
        response = client.post("/api/import/sessions/nope/adopt", json={"confirm": True})
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "IMPORT_SESSION_NOT_FOUND"

    def test_happy_path_answers_receipt_plus_refreshed_session(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch)
        client = _make_client(world.adapter, OWNER)
        response = client.post(
            f"/api/import/sessions/{SESSION_ID}/adopt",
            json={"confirm": True, "repo_ref": REPO_SLUG},
        )
        assert response.status_code == 200
        body = response.json()
        adoption = body["adoption"]
        assert adoption["status"] == "adopted"
        assert adoption["repoCommitted"] is True
        assert adoption["guards"] == {"preventDestroy": True, "ignoreChanges": "all"}
        assert adoption["guardReport"][0]["preventDestroy"] is True
        assert adoption["stripped"]["deletedFiles"] == ["imports.tf"]
        assert adoption["driftBaseline"] == {"registered": True, "existed": False}
        assert adoption["commits"][0]["path"] == "generated.tf"
        assert body["session"]["status"] == "adopted"
        assert body["session"]["projectId"] == PROJECT

    def test_service_refusal_translates_to_the_house_envelope(
        self, tmp_path: Path, monkeypatch
    ):
        world = _make_world(tmp_path, monkeypatch, state_enabled=False)
        client = _make_client(world.adapter, OWNER)
        response = client.post(
            f"/api/import/sessions/{SESSION_ID}/adopt", json={"confirm": True}
        )
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["code"] == "STATE_BACKEND_DISABLED"
        assert detail["error"] == "STATE_BACKEND_DISABLED"


def _rmtree(target: Path) -> None:
    """Tiny recursive delete (stdlib-only, test-local)."""
    if target.is_dir():
        for child in sorted(target.iterdir()):
            _rmtree(child)
        target.rmdir()
        return
    if target.exists():
        target.unlink()
