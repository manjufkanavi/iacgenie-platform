# SPDX-License-Identifier: MPL-2.0
"""F1.2 configuration-management API — router + worker-side tests (no DB, no docker).

Strategy cloned from ``tests/unit/test_cost_api.py``: build a MINIMAL FastAPI app
containing only :mod:`routers.cm`, then neutralise the seams it depends on:

  * authentication — ``app.dependency_overrides[verify_access_token]`` returns a
    canned user, so no Keycloak/JWT machinery enters a unit test;
  * the DB adapter — ``app.dependency_overrides[cm.get_cm_adapter]`` decides
    whether the process "has" a database. ``None`` exercises the honest 503/empty
    paths; :class:`FakeCmAdapter` exercises persistence;
  * Celery — tests monkeypatch ``cm.dispatch_cm`` (NOT Celery) and record
    ``(task_name, run_id)``;
  * the container runtime — ``cm_runner.run_stream`` is replaced, so no docker
    daemon is contacted.

The worker half (:func:`services.cm_runner.execute_cm_run`) is covered here too:
it is the code the ``cm_converge`` / ``cm_verify`` tasks delegate to, and it
shares the same fake adapter.

NOTE ON NAMING: the plan sketched this seam as ``cm.dispatch_cm_task``; the
normative section of the plan defines ``dispatch_cm``, which is what ships (and
what these tests monkeypatch).

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_api.py -q
"""

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.cm as cm  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import cm_runner  # noqa: E402

ADMIN = {"uid": "uid-owner", "email": "owner@example.com", "role": "owner"}
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}

PROJECT = "proj-1"
BASE_TIME = datetime(2026, 12, 1, 12, 0, 0)

BINDING_COLUMNS = (
    "id",
    "project_id",
    "name",
    "cm_type",
    "inventory",
    "config",
    "secret_ref",
    "enabled",
    # F1.5 (migration 024) - kept in lockstep with routers.cm._BINDING_COLUMNS.
    "repo_url",
    "repo_branch",
    "repo_subdir",
    "inventory_mode",
    "created_by",
    "created_at",
    "updated_at",
)

RUN_COLUMNS = (
    "id",
    "project_id",
    "binding_id",
    "kind",
    "mechanism",
    "status",
    "image",
    "exit_code",
    "summary",
    "celery_task_id",
    "error",
    "created_by",
    "started_at",
    "finished_at",
    "created_at",
)

JOIN_COLUMNS = (
    "id",
    "project_id",
    "binding_id",
    "kind",
    "status",
    "image",
    "argv",
    "exit_code",
    "summary",
    "error",
    "created_at",
    "started_at",
    "finished_at",
    "cm_type",
    "enabled",
    "inventory",
    "config",
    "secret_ref",
)

INVENTORY_COLUMNS = ("id", "name", "cm_type", "inventory")


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeCmAdapter:
    """Just enough SQL for ``cm_bindings`` / ``cm_runs``.

    Deliberately dumb: it pattern-matches the statements the router and the
    runner emit and keeps rows in plain dicts, returning POSITIONAL tuples (the
    shape a cursor hands back) so the row-mapping code is exercised for real.
    """

    def __init__(self, *, manager: bool = True, fail_insert: Optional[Exception] = None) -> None:
        self.bindings: Dict[str, Dict[str, Any]] = {}
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.statements: List[str] = []
        self.manager = manager
        self.fail_insert = fail_insert
        self._clock = BASE_TIME

    # -- authorisation probes used by routers.cm._require_cm_manager ----------
    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        return {"id": project_id, "owner": uid} if self.manager else None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        if self.manager:
            return [{"user_id": uid, "role": "owner", "email": ADMIN["email"]}]
        return [{"user_id": "uid-somebody-else", "role": "admin", "email": "x@example.com"}]

    # -- driver surface -------------------------------------------------------
    def _tick(self) -> datetime:
        self._clock += timedelta(minutes=1)
        return self._clock

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)

        # ---- cm_bindings ----------------------------------------------------
        if statement.startswith("INSERT INTO cm_bindings"):
            if self.fail_insert is not None:
                raise self.fail_insert
            row = {
                "id": params["id"],
                "project_id": params["project_id"],
                "name": params["name"],
                "cm_type": params["cm_type"],
                "inventory": params["inventory"],
                "config": params["config"],
                "secret_ref": params["secret_ref"],
                "enabled": params["enabled"],
                "repo_url": params.get("repo_url"),
                "repo_branch": params.get("repo_branch"),
                "repo_subdir": params.get("repo_subdir"),
                "inventory_mode": params.get("inventory_mode"),
                "created_by": params["created_by"],
                "created_at": self._tick(),
                "updated_at": self._tick(),
            }
            self.bindings[row["id"]] = row
            return [self._binding_tuple(row)]

        if statement.startswith("UPDATE cm_bindings SET"):
            binding = self.bindings.get(params["binding_id"])
            if binding is None or binding["project_id"] != params["project_id"]:
                return []
            for column in (
                "name",
                "inventory",
                "config",
                "secret_ref",
                "enabled",
                "repo_url",
                "repo_branch",
                "repo_subdir",
                "inventory_mode",
            ):
                if column in params:
                    binding[column] = params[column]
                elif column in statement:
                    # Supplied as NULL (cleared) - the assignment is present.
                    binding[column] = None
            binding["updated_at"] = self._tick()
            return []

        if statement.startswith("SELECT id FROM cm_bindings"):
            return [
                (binding["id"],)
                for binding in self.bindings.values()
                if binding["project_id"] == params["project_id"]
                and binding["name"] == params["name"]
            ]

        if statement.startswith(
            "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, "
            "enabled, repo_url, repo_branch, repo_subdir, inventory_mode, "
            "created_by, created_at, updated_at FROM cm_bindings "
            "WHERE project_id = %(project_id)s AND id ="
        ):
            binding = self.bindings.get(params["binding_id"])
            if binding is None or binding["project_id"] != params["project_id"]:
                return []
            return [self._binding_tuple(binding)]

        if statement.startswith("SELECT id, name, cm_type, inventory FROM cm_bindings"):
            return [
                (
                    binding["id"],
                    binding["name"],
                    binding["cm_type"],
                    binding["inventory"],
                )
                for binding in sorted(
                    self.bindings.values(), key=lambda item: item["name"]
                )
                if binding["project_id"] == params["project_id"] and binding["enabled"]
            ]

        if statement.startswith(
            "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, "
            "enabled, repo_url, repo_branch, repo_subdir, inventory_mode, "
            "created_by, created_at, updated_at FROM cm_bindings"
        ):
            rows = [
                binding
                for binding in self.bindings.values()
                if binding["project_id"] == params["project_id"]
                and (not params.get("cm_type") or binding["cm_type"] == params["cm_type"])
                and (params.get("enabled") is None or binding["enabled"] == params["enabled"])
            ]
            rows.sort(key=lambda item: item["created_at"], reverse=True)
            return [self._binding_tuple(row) for row in rows]

        # ---- cm_runs --------------------------------------------------------
        if statement.startswith("INSERT INTO cm_runs"):
            row = {
                "id": params["id"],
                "project_id": params["project_id"],
                "binding_id": params["binding_id"],
                "kind": params["kind"],
                "mechanism": params.get("mechanism"),
                "status": params["status"],
                "image": None,
                "exit_code": None,
                "summary": None,
                "celery_task_id": params["celery_task_id"],
                "error": None,
                "created_by": params["created_by"],
                "started_at": None,
                "finished_at": None,
                "created_at": self._tick(),
            }
            self.runs[row["id"]] = row
            return [self._run_tuple(row)]

        if statement.startswith("UPDATE cm_runs SET celery_task_id"):
            run = self.runs.get(params["run_id"])
            if run is not None:
                run["celery_task_id"] = params["celery_task_id"]
            return []

        if statement.startswith("UPDATE cm_runs SET status = 'running'"):
            run = self.runs.get(params["run_id"])
            if run is not None:
                run["status"] = "running"
                run["started_at"] = self._tick()
            return []

        if statement.startswith("UPDATE cm_runs SET image ="):
            run = self.runs.get(params["run_id"])
            if run is not None:
                run["image"] = params["image"]
            return []

        if statement.startswith("UPDATE cm_runs SET status = %(status)s"):
            run = self.runs.get(params["run_id"])
            if run is not None:
                run.update(
                    {
                        "status": params["status"],
                        "exit_code": params["exit_code"],
                        "log_tail": params["log_tail"],
                        "summary": params["summary"],
                        "error": params["error"],
                        "finished_at": self._tick(),
                    }
                )
            return []

        if statement.startswith("SELECT r.id, r.project_id, r.binding_id"):
            run = next(
                (candidate for candidate in self.runs.values() if candidate["id"] == params["run_id"]),
                None,
            )
            if run is None:
                return []
            binding = self.bindings.get(run["binding_id"])
            if binding is None:
                return []
            return [
                (
                    run["id"],
                    run["project_id"],
                    run["binding_id"],
                    run["kind"],
                    run["status"],
                    run["image"],
                    None,
                    run["exit_code"],
                    run["summary"],
                    run["error"],
                    run["created_at"],
                    run["started_at"],
                    run["finished_at"],
                    binding["cm_type"],
                    binding["enabled"],
                    binding["inventory"],
                    binding["config"],
                    binding["secret_ref"],
                )
            ]

        if statement.startswith(
            "SELECT id, project_id, binding_id, kind, mechanism, status, image, "
            "exit_code, summary, celery_task_id, error, created_by, started_at, "
            "finished_at, created_at, target_host, source_event_id "
            "FROM cm_runs WHERE id ="
        ):
            run = self.runs.get(params["run_id"])
            if run is None or run["project_id"] != params["project_id"]:
                return []
            return [self._run_tuple(run)]

        if statement.startswith(
            "SELECT id, project_id, binding_id, kind, mechanism, status, image, "
            "exit_code, summary, celery_task_id, error, created_by, started_at, "
            "finished_at, created_at, target_host, source_event_id "
            "FROM cm_runs WHERE project_id ="
        ):
            rows = [
                run
                for run in self.runs.values()
                if run["project_id"] == params["project_id"]
                and (not params.get("kind") or run["kind"] == params["kind"])
                and (not params.get("status") or run["status"] == params["status"])
            ]
            rows.sort(key=lambda item: item["created_at"], reverse=True)
            offset = int(params.get("offset") or 0)
            limit = int(params.get("limit") or 50)
            return [self._run_tuple(row) for row in rows[offset : offset + limit]]

        raise AssertionError(f"unexpected SQL: {statement}")

    # -- row shapes -----------------------------------------------------------
    def _binding_tuple(self, row: Dict[str, Any]) -> tuple:
        return tuple(row[column] for column in BINDING_COLUMNS)

    def _run_tuple(self, row: Dict[str, Any]) -> tuple:
        return tuple(row.get(column) for column in RUN_COLUMNS)

    def seed_binding(self, **overrides: Any) -> Dict[str, Any]:
        """Convenience: plant a binding without going through HTTP."""
        row = {
            "id": overrides.pop("id", "bind-seed"),
            "project_id": overrides.pop("project_id", PROJECT),
            "name": overrides.pop("name", "web-tier"),
            "cm_type": overrides.pop("cm_type", "ansible"),
            "inventory": overrides.pop("inventory", {"hosts": []}),
            "config": overrides.pop("config", {}),
            "secret_ref": overrides.pop("secret_ref", None),
            "enabled": overrides.pop("enabled", True),
            "repo_url": overrides.pop("repo_url", None),
            "repo_branch": overrides.pop("repo_branch", None),
            "repo_subdir": overrides.pop("repo_subdir", None),
            "inventory_mode": overrides.pop("inventory_mode", "tofu_outputs"),
            "created_by": "uid-owner",
            "created_at": self._tick(),
            "updated_at": self._tick(),
        }
        self.bindings[row["id"]] = row
        return row


def _build_app(adapter: Any, user: Optional[Dict[str, Any]] = None) -> FastAPI:
    app = FastAPI()
    app.include_router(cm.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or ADMIN)
    app.dependency_overrides[cm.get_cm_adapter] = lambda: adapter
    return app


@pytest.fixture()
def adapter() -> FakeCmAdapter:
    return FakeCmAdapter()


@pytest.fixture()
def client(adapter: FakeCmAdapter) -> TestClient:
    return TestClient(_build_app(adapter))


@pytest.fixture()
def dispatched(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    """Record (task_name, run_id) instead of talking to a broker."""
    calls: List[tuple] = []

    def fake_dispatch(task_name: str, run_id: str) -> str:
        calls.append((task_name, run_id))
        return f"celery-{len(calls)}"

    monkeypatch.setattr(cm, "dispatch_cm", fake_dispatch)
    return calls


@pytest.fixture()
def workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cm"
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("IACGENIE_RUNNER_VERSION", "1.0.0")
    return root


# ---------------------------------------------------------------------------
# POST /api/cm/{project_id}/bindings
# ---------------------------------------------------------------------------


def test_create_binding_persists_and_answers_201(client: TestClient, adapter: FakeCmAdapter):
    response = client.post(
        f"/api/cm/{PROJECT}/bindings",
        json={
            "name": "web-tier",
            "cm_type": "ansible",
            "inventory": {"hosts": [{"hostname": "web1", "address": "10.0.0.5"}]},
            "config": {"playbook": "site.yml"},
        },
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["persisted"] is True
    binding = body["binding"]
    assert binding["cm_type"] == "ansible"
    assert binding["enabled"] is True
    assert binding["created_by"] == ADMIN["uid"]
    assert binding["inventory"]["hosts"][0]["hostname"] == "web1"
    assert len(adapter.bindings) == 1
    assert any("INSERT INTO cm_bindings" in sql for sql in adapter.statements)


def test_duplicate_binding_name_is_a_conflict(client: TestClient):
    payload = {"name": "web-tier", "cm_type": "ansible"}

    first = client.post(f"/api/cm/{PROJECT}/bindings", json=payload)
    second = client.post(f"/api/cm/{PROJECT}/bindings", json=payload)

    assert first.status_code == 201
    assert second.status_code == 409, second.text
    assert second.json()["detail"]["code"] == "BINDING_EXISTS"


def test_a_unique_race_still_answers_409(monkeypatch: pytest.MonkeyPatch):
    class Racing(FakeCmAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.fail_insert = Exception(
                'duplicate key value violates unique constraint "uq_cm_bindings_project_name"'
            )

    racing = Racing()
    racing_fail = TestClient(_build_app(racing))

    response = racing_fail.post(
        f"/api/cm/{PROJECT}/bindings", json={"name": "web-tier", "cm_type": "chef"}
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "BINDING_EXISTS"


def test_argv_outside_the_tool_allowlist_is_a_structured_422(client: TestClient, adapter):
    response = client.post(
        f"/api/cm/{PROJECT}/bindings",
        json={"name": "oops", "cm_type": "ansible", "config": {"argv": ["rm", "-rf", "/"]}},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "ARGV_NOT_ALLOWED"
    assert "rm" in detail["message"]
    # Nothing half-created: the rejection happens BEFORE the INSERT.
    assert adapter.bindings == {}
    assert not any("INSERT INTO cm_bindings" in sql for sql in adapter.statements)


def test_an_allowlisted_argv_override_is_accepted(client: TestClient, adapter):
    response = client.post(
        f"/api/cm/{PROJECT}/bindings",
        json={
            "name": "lint-only",
            "cm_type": "ansible",
            "config": {"argv": ["ansible-lint", "."]},
        },
    )

    assert response.status_code == 201, response.text
    stored = next(iter(adapter.bindings.values()))
    assert '"ansible-lint"' in stored["config"]


def test_an_unknown_cm_type_is_rejected():
    response = TestClient(_build_app(FakeCmAdapter())).post(
        f"/api/cm/{PROJECT}/bindings", json={"name": "x", "cm_type": "saltstack"}
    )

    # Framework-owned 422 (the Literal on BindingCreate) - still a refusal.
    assert response.status_code == 422, response.text


def test_a_viewer_cannot_declare_bindings(client: TestClient):
    outsider = TestClient(_build_app(FakeCmAdapter(manager=False), user=VIEWER))

    response = outsider.post(
        f"/api/cm/{PROJECT}/bindings", json={"name": "rogue", "cm_type": "ansible"}
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "CM_MANAGER_REQUIRED"


# ---------------------------------------------------------------------------
# GET /api/cm/{project_id}/bindings
# ---------------------------------------------------------------------------


def test_list_bindings_filters_by_type_and_enabled(client: TestClient, adapter):
    adapter.seed_binding(id="b1", name="ansible-one", cm_type="ansible")
    adapter.seed_binding(id="b2", name="chef-one", cm_type="chef")
    adapter.seed_binding(id="b3", name="paused", cm_type="puppet", enabled=False)

    everything = client.get(f"/api/cm/{PROJECT}/bindings").json()
    assert everything["count"] == 3

    ansible_only = client.get(f"/api/cm/{PROJECT}/bindings", params={"cm_type": "ansible"}).json()
    assert [item["id"] for item in ansible_only["bindings"]] == ["b1"]

    enabled_only = client.get(f"/api/cm/{PROJECT}/bindings", params={"enabled": "true"}).json()
    assert {item["id"] for item in enabled_only["bindings"]} == {"b1", "b2"}


# ---------------------------------------------------------------------------
# POST /api/cm/{project_id}/runs  ·  /verify
# ---------------------------------------------------------------------------


def test_launching_a_run_queues_it_and_dispatches_cm_converge(
    client: TestClient, adapter: FakeCmAdapter, dispatched: List[tuple]
):
    adapter.seed_binding(id="b1")

    response = client.post(f"/api/cm/{PROJECT}/runs", json={"binding_id": "b1"})

    assert response.status_code == 202, response.text
    run = response.json()["run"]
    assert run["kind"] == "converge"
    assert run["status"] == "queued"
    assert run["celery_task_id"] == "celery-1"
    assert dispatched == [("cm_converge", run["id"])]
    assert adapter.runs[run["id"]]["status"] == "queued"


def test_verify_dispatches_the_verifier(client: TestClient, adapter, dispatched):
    adapter.seed_binding(id="b1")

    response = client.post(f"/api/cm/{PROJECT}/verify", json={"binding_id": "b1"})

    assert response.status_code == 202, response.text
    assert response.json()["run"]["kind"] == "verify"
    assert dispatched == [("cm_verify", response.json()["run"]["id"])]


def test_a_binding_from_another_project_is_a_404(client: TestClient, adapter):
    adapter.seed_binding(id="b-other", project_id="proj-OTHER")

    response = client.post(f"/api/cm/{PROJECT}/runs", json={"binding_id": "b-other"})

    assert response.status_code == 404, response.text
    assert response.json()["detail"]["code"] == "BINDING_NOT_FOUND"
    assert adapter.runs == {}


def test_an_unreachable_queue_leaves_an_honest_queued_row(
    client: TestClient, adapter, monkeypatch: pytest.MonkeyPatch
):
    adapter.seed_binding(id="b1")

    def exploding(task_name: str, run_id: str) -> str:
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(cm, "dispatch_cm", exploding)

    response = client.post(f"/api/cm/{PROJECT}/runs", json={"binding_id": "b1"})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "QUEUE_UNAVAILABLE"
    # The row SURVIVES as queued - the API does not pretend the run vanished.
    assert [run["status"] for run in adapter.runs.values()] == ["queued"]


def test_mutations_need_a_database_connection(monkeypatch: pytest.MonkeyPatch):
    app = _build_app(None)
    plain = TestClient(app)

    response = plain.post(f"/api/cm/{PROJECT}/runs", json={"binding_id": "b1"})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "CM_NO_DATABASE"


# ---------------------------------------------------------------------------
# POST /api/cm/{project_id}/dry-run
# ---------------------------------------------------------------------------


def test_dry_run_reports_the_containers_own_exit_code(
    client: TestClient, adapter: FakeCmAdapter, workspace: Path, monkeypatch
):
    adapter.seed_binding(
        id="b1",
        inventory={"hosts": [{"hostname": "web1", "address": "10.0.0.5"}]},
    )
    seen: Dict[str, Any] = {}

    def fake_run_stream(image, argv, cwd, env, timeout_seconds, on_line):
        seen.update(
            {"image": image, "argv": argv, "cwd": cwd, "timeout": timeout_seconds, "env": env}
        )
        return {"exit_code": 0, "timed_out": False, "output_tail": "changed=0"}

    monkeypatch.setattr(cm_runner, "run_stream", fake_run_stream)

    response = client.post(f"/api/cm/{PROJECT}/dry-run", json={"binding_id": "b1"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["exit_code"] == 0
    assert body["output_tail"] == "changed=0"
    assert body["image"] == "iacgenie-runner-cm-ansible:1.0.0"
    # The LOOK-ONLY vector, not the mutating one.
    assert seen["argv"][-2:] == ["--check", "--diff"]
    assert seen["timeout"] == cm_runner.timeout_for_kind("dry-run")
    assert (seen["cwd"] / "inventory.ini").exists()

    run = next(iter(adapter.runs.values()))
    assert run["kind"] == "dry-run"
    assert run["status"] == "succeeded"
    assert run["exit_code"] == 0


def test_dry_run_without_a_container_runtime_is_an_honest_503(
    client: TestClient, adapter, workspace, monkeypatch
):
    adapter.seed_binding(id="b1")

    def no_runtime(image, argv, cwd, env, timeout_seconds, on_line):
        raise cm_runner.CmRuntimeError("docker CLI not found on PATH")

    monkeypatch.setattr(cm_runner, "run_stream", no_runtime)

    response = client.post(f"/api/cm/{PROJECT}/dry-run", json={"binding_id": "b1"})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "RUNTIME_UNAVAILABLE"
    run = next(iter(adapter.runs.values()))
    assert run["status"] == "failed"
    assert run["error"] == "runtime_unavailable"


def test_dry_run_reports_a_failing_vector_as_not_ok(
    client: TestClient, adapter, workspace, monkeypatch
):
    adapter.seed_binding(id="b1")
    monkeypatch.setattr(
        cm_runner,
        "run_stream",
        lambda *args, **kwargs: {
            "exit_code": 2,
            "timed_out": False,
            "output_tail": "fatal: playbook not found",
        },
    )

    body = client.post(f"/api/cm/{PROJECT}/dry-run", json={"binding_id": "b1"}).json()

    assert body["ok"] is False
    assert body["exit_code"] == 2
    assert "fatal" in body["output_tail"]
    assert next(iter(adapter.runs.values()))["status"] == "failed"


def test_dry_run_never_resolves_secrets_in_the_api_process(
    client: TestClient, adapter, workspace, monkeypatch
):
    adapter.seed_binding(id="b1", secret_ref="secret/data/iacgenie/web")
    captured: Dict[str, Any] = {}

    def fake_run_stream(image, argv, cwd, env, timeout_seconds, on_line):
        captured["env"] = env
        return {"exit_code": 0, "timed_out": False, "output_tail": ""}

    monkeypatch.setattr(cm_runner, "run_stream", fake_run_stream)

    def exploding_secret(reference: str) -> str:  # pragma: no cover - must not run
        raise AssertionError("dry-run must not touch the secret backend")

    monkeypatch.setattr(cm_runner, "_resolve_secret", exploding_secret)

    response = client.post(f"/api/cm/{PROJECT}/dry-run", json={"binding_id": "b1"})

    assert response.status_code == 200, response.text
    assert captured["env"] == {}


# ---------------------------------------------------------------------------
# Missing CLIs: 409 CLI_UNAVAILABLE on every synchronous door
# ---------------------------------------------------------------------------


def test_preview_endpoint_answers_409_when_the_cli_is_absent(
    client: TestClient, adapter: FakeCmAdapter, workspace: Path, monkeypatch
):
    """An unbundled CLI is a CONFLICT WITH REALITY, not a bad request.

    The chef image is library-only (card t_60410efb), so ``chef_inspec_verify``
    can never execute on the current pin. The answer must arrive BEFORE the
    container - and it must be 409, never a 422 that implies the operator wrote
    something illegal.
    """
    adapter.seed_binding(id="b1", cm_type="chef")

    def never_spawn(*args: Any, **kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("a missing CLI must never reach the container runtime")

    monkeypatch.setattr(cm_runner, "run_stream", never_spawn)

    response = client.post(
        f"/api/cm/{PROJECT}/preview",
        json={"binding_id": "b1", "mechanism": "chef_inspec_verify"},
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "CLI_UNAVAILABLE"
    # Actionable: the message names the program that is missing.
    assert "inspec" in detail["message"]
    # And the attempt is still AUDITED - a silent refusal hides operational pain.
    run = next(iter(adapter.runs.values()))
    assert run["status"] == "failed"
    assert str(run["error"]).startswith("cli_unavailable:")


def test_dry_run_chef_hits_the_same_wall(
    client: TestClient, adapter: FakeCmAdapter, workspace: Path, monkeypatch
):
    """Chef's dry-run vector IS ``inspec exec profiles`` - same gap, same door."""
    adapter.seed_binding(id="b1", cm_type="chef")

    def never_spawn(*args: Any, **kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("a missing CLI must never reach the container runtime")

    monkeypatch.setattr(cm_runner, "run_stream", never_spawn)

    response = client.post(f"/api/cm/{PROJECT}/dry-run", json={"binding_id": "b1"})

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "CLI_UNAVAILABLE"
    run = next(iter(adapter.runs.values()))
    assert run["status"] == "failed"
    assert str(run["error"]).startswith("cli_unavailable:")


# ---------------------------------------------------------------------------
# GET /api/cm/{project_id}/runs
# ---------------------------------------------------------------------------


def test_run_history_is_newest_first_and_paginated(client: TestClient, adapter):
    adapter.seed_binding(id="b1")
    for index in range(5):
        client.post(f"/api/cm/{PROJECT}/runs", json={"binding_id": "b1"})

    page = client.get(f"/api/cm/{PROJECT}/runs", params={"limit": 2}).json()

    assert page["count"] == 2
    assert page["limit"] == 2
    stamps = [item["created_at"] for item in page["runs"]]
    assert stamps == sorted(stamps, reverse=True)

    second = client.get(f"/api/cm/{PROJECT}/runs", params={"limit": 2, "offset": 2}).json()
    assert {item["id"] for item in second["runs"]}.isdisjoint({item["id"] for item in page["runs"]})


def test_run_history_filters_by_kind_and_status(client: TestClient, adapter):
    adapter.seed_binding(id="b1")
    client.post(f"/api/cm/{PROJECT}/runs", json={"binding_id": "b1"})
    client.post(f"/api/cm/{PROJECT}/verify", json={"binding_id": "b1"})

    verifies = client.get(f"/api/cm/{PROJECT}/runs", params={"kind": "verify"}).json()
    assert [item["kind"] for item in verifies["runs"]] == ["verify"]

    queued = client.get(f"/api/cm/{PROJECT}/runs", params={"status": "queued"}).json()
    assert queued["count"] == 2

    failed = client.get(f"/api/cm/{PROJECT}/runs", params={"status": "failed"}).json()
    assert failed["count"] == 0


def test_run_pages_do_not_drag_log_tails_through_the_dashboard(client: TestClient, adapter):
    adapter.seed_binding(id="b1")
    client.post(f"/api/cm/{PROJECT}/runs", json={"binding_id": "b1"})

    run = client.get(f"/api/cm/{PROJECT}/runs").json()["runs"][0]

    assert "log_tail" not in run


# ---------------------------------------------------------------------------
# GET /api/cm/{project_id}/inventory
# ---------------------------------------------------------------------------


def test_inventory_aggregates_and_normalises_targets(client: TestClient, adapter):
    adapter.seed_binding(
        id="b1",
        name="web",
        inventory={
            "hosts": [
                {"hostname": "web1", "address": "10.0.0.5", "user": "ubuntu", "port": 22},
                {"hostname": "web2", "address": "10.0.0.6"},
            ],
            "groups": {"canary": ["web2"]},
        },
    )
    adapter.seed_binding(id="b2", name="db", cm_type="chef", inventory={"hosts": []})

    body = client.get(f"/api/cm/{PROJECT}/inventory").json()

    assert body["totals"] == {"hosts": 2, "bindings": 2}
    web = next(target for target in body["targets"] if target["name"] == "web")
    assert web["hosts"][0] == {
        "hostname": "web1",
        "address": "10.0.0.5",
        "port": 22,
        "user": "ubuntu",
        "groups": [],
    }
    assert web["hosts"][1]["groups"] == ["canary"]


def test_empty_inventory_contributes_zero_hosts_not_fabricated_ones(client, adapter):
    adapter.seed_binding(id="b1", name="empty", inventory={})

    body = client.get(f"/api/cm/{PROJECT}/inventory").json()

    assert body["totals"] == {"hosts": 0, "bindings": 1}
    assert body["targets"][0]["hosts"] == []


def test_disabled_bindings_are_absent_from_the_inventory(client, adapter):
    adapter.seed_binding(id="b1", inventory={"hosts": [{"hostname": "web1"}]})
    adapter.seed_binding(id="b2", name="paused", enabled=False, inventory={"hosts": [{"hostname": "db1"}]})

    body = client.get(f"/api/cm/{PROJECT}/inventory").json()

    assert body["totals"]["bindings"] == 1
    assert body["totals"]["hosts"] == 1


# ---------------------------------------------------------------------------
# Honesty / auth guards
# ---------------------------------------------------------------------------


def test_reads_report_the_truth_about_a_missing_database():
    plain = TestClient(_build_app(None))

    assert plain.get(f"/api/cm/{PROJECT}/bindings").json() == {
        "bindings": [],
        "count": 0,
        "db_connected": False,
    }
    runs = plain.get(f"/api/cm/{PROJECT}/runs").json()
    assert runs["runs"] == [] and runs["db_connected"] is False
    inventory = plain.get(f"/api/cm/{PROJECT}/inventory").json()
    assert inventory["totals"] == {"hosts": 0, "bindings": 0}


def test_every_endpoint_demands_authentication():
    app = FastAPI()
    app.include_router(cm.router)
    plain = TestClient(app)

    assert plain.post(f"/api/cm/{PROJECT}/runs", json={"binding_id": "b"}).status_code in (401, 403)
    assert plain.get(f"/api/cm/{PROJECT}/bindings").status_code in (401, 403)
    assert plain.get(f"/api/cm/{PROJECT}/inventory").status_code in (401, 403)
    assert plain.post(f"/api/cm/{PROJECT}/dry-run", json={"binding_id": "b"}).status_code in (401, 403)


# ---------------------------------------------------------------------------
# Worker side: services.cm_runner.execute_cm_run
# ---------------------------------------------------------------------------


def _seed_run(adapter: FakeCmAdapter, *, kind: str = "converge", **binding_overrides: Any) -> str:
    binding = adapter.seed_binding(**binding_overrides)
    adapter.runs["run-1"] = {
        "id": "run-1",
        "project_id": binding["project_id"],
        "binding_id": binding["id"],
        "kind": kind,
        "mechanism": None,
        "status": "queued",
        "image": None,
        "exit_code": None,
        "summary": None,
        "celery_task_id": None,
        "error": None,
        "created_by": "uid-owner",
        "started_at": None,
        "finished_at": None,
        "created_at": BASE_TIME,
    }
    return "run-1"


def test_execute_cm_run_walks_queued_running_succeeded(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter, inventory={"hosts": [{"hostname": "web1", "address": "10.0.0.5"}]})
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)
    events: List[tuple] = []
    captured: Dict[str, Any] = {}

    def fake_run_stream(image, argv, cwd, env, timeout_seconds, on_line):
        captured.update({"image": image, "argv": argv, "timeout": timeout_seconds})
        on_line("stdout", "PLAY [all] ********")
        return {"exit_code": 0, "timed_out": False, "output_tail": "ok=1"}

    monkeypatch.setattr(cm_runner, "run_stream", fake_run_stream)

    result = asyncio.run(
        cm_runner.execute_cm_run("run-1", on_event=lambda kind, data: events.append((kind, data)))
    )

    assert result == {"run_id": "run-1", "status": "succeeded", "exit_code": 0}
    run = adapter.runs["run-1"]
    assert run["status"] == "succeeded"
    assert run["exit_code"] == 0
    assert run["started_at"] is not None and run["finished_at"] is not None
    assert run["image"] == "iacgenie-runner-cm-ansible:1.0.0"
    assert captured["argv"] == ["ansible-playbook", "site.yml", "-i", "inventory.ini"]
    assert captured["timeout"] == cm_runner.timeout_for_kind("converge")
    assert (workspace / "proj-1" / "bind-seed" / "inventory.ini").exists()
    assert [event[0] for event in events] == ["log", "complete"]
    assert events[0][1] == {"channel": "stdout", "line": "PLAY [all] ********"}


def test_execute_cm_run_marks_a_non_zero_exit_as_failed(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter)
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)
    events: List[tuple] = []
    monkeypatch.setattr(
        cm_runner,
        "run_stream",
        lambda *args, **kwargs: {"exit_code": 3, "timed_out": False, "output_tail": "boom"},
    )

    result = asyncio.run(
        cm_runner.execute_cm_run("run-1", on_event=lambda kind, data: events.append((kind, data)))
    )

    assert result["status"] == "failed"
    assert adapter.runs["run-1"]["status"] == "failed"
    assert adapter.runs["run-1"]["error"] == "exit_3"
    assert events[-1][0] == "failed"


def test_execute_cm_run_bounds_the_durable_log_tail(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter)
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)
    monster = "x" * (cm_runner.LOG_TAIL_BYTES * 3)
    monkeypatch.setattr(
        cm_runner,
        "run_stream",
        lambda *args, **kwargs: {"exit_code": 0, "timed_out": False, "output_tail": monster},
    )

    asyncio.run(cm_runner.execute_cm_run("run-1"))

    stored = adapter.runs["run-1"]["log_tail"]
    assert len(stored.encode("utf-8")) <= cm_runner.LOG_TAIL_BYTES


def test_execute_cm_run_skips_a_ghost_run_without_raising(monkeypatch: pytest.MonkeyPatch):
    adapter = FakeCmAdapter()
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)

    def never_called(*args: Any, **kwargs: Any):  # pragma: no cover
        raise AssertionError("a ghost run must never reach the container")

    monkeypatch.setattr(cm_runner, "run_stream", never_called)

    result = asyncio.run(cm_runner.execute_cm_run("does-not-exist"))

    assert result["status"] == "skipped"
    assert result["reason"] == "run_not_found"


def test_execute_cm_run_skips_honestly_without_a_database(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cm_runner, "_adapter", lambda: None)

    result = asyncio.run(cm_runner.execute_cm_run("run-1"))

    assert result["status"] == "skipped"
    assert result["reason"] == "no_database_adapter"


def test_execute_cm_run_refuses_a_disabled_binding(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter, enabled=False)
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)

    def never_called(*args: Any, **kwargs: Any):  # pragma: no cover
        raise AssertionError("a disabled binding must not execute")

    monkeypatch.setattr(cm_runner, "run_stream", never_called)

    result = asyncio.run(cm_runner.execute_cm_run("run-1"))

    assert result["status"] == "failed"
    assert adapter.runs["run-1"]["error"] == "binding_disabled"


def test_execute_cm_run_classifies_a_missing_cli(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    """Celery-side twin of the 409: the ROW carries the precise diagnosis.

    ``cli_unavailable:inspec`` is machine-readable, so dashboards can count this
    gap instead of lumping it into the undifferentiated ``runtime_unavailable``.
    """
    adapter = FakeCmAdapter()
    _seed_run(adapter, kind="verify", cm_type="chef")
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)

    def never_spawn(*args: Any, **kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("a missing CLI must never reach the container runtime")

    monkeypatch.setattr(cm_runner, "run_stream", never_spawn)

    result = asyncio.run(cm_runner.execute_cm_run("run-1"))

    assert result["status"] == "failed"
    assert adapter.runs["run-1"]["error"] == "cli_unavailable:inspec"


def test_execute_cm_run_reports_a_missing_runtime(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter)
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)

    def no_runtime(*args: Any, **kwargs: Any):
        raise cm_runner.CmRuntimeError("docker CLI not found")

    monkeypatch.setattr(cm_runner, "run_stream", no_runtime)

    result = asyncio.run(cm_runner.execute_cm_run("run-1"))

    assert result["status"] == "failed"
    assert adapter.runs["run-1"]["error"] == "runtime_unavailable"


def test_execute_cm_run_passes_the_secret_only_through_the_environment(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter, secret_ref="secret/data/iacgenie/web")
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)
    captured: Dict[str, Any] = {}

    def fake_resolve(reference: str) -> str:
        assert reference == "secret/data/iacgenie/web"
        return "hunter2"

    def fake_run_stream(image, argv, cwd, env, timeout_seconds, on_line):
        captured["env"] = dict(env)
        return {"exit_code": 0, "timed_out": False, "output_tail": ""}

    monkeypatch.setattr(cm_runner, "_resolve_secret", fake_resolve)
    monkeypatch.setattr(cm_runner, "run_stream", fake_run_stream)

    asyncio.run(cm_runner.execute_cm_run("run-1"))

    assert captured["env"] == {"CM_SECRET": "hunter2"}


def test_execute_cm_run_fails_cleanly_when_the_secret_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter, secret_ref="secret/data/iacgenie/missing")
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)

    def failing_resolve(reference: str) -> str:
        raise cm_runner.CmRuntimeError(f"secret_ref {reference!r} could not be read")

    def never_called(*args: Any, **kwargs: Any):  # pragma: no cover
        raise AssertionError("no container may start without its credentials")

    monkeypatch.setattr(cm_runner, "_resolve_secret", failing_resolve)
    monkeypatch.setattr(cm_runner, "run_stream", never_called)

    result = asyncio.run(cm_runner.execute_cm_run("run-1"))

    assert result["status"] == "failed"
    assert adapter.runs["run-1"]["error"] == "secret_unresolved"


def test_execute_cm_run_honours_a_binding_argv_override(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter, config={"argv": ["ansible-lint", "."]})
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)
    captured: Dict[str, Any] = {}

    def fake_run_stream(image, argv, cwd, env, timeout_seconds, on_line):
        captured["argv"] = argv
        return {"exit_code": 0, "timed_out": False, "output_tail": ""}

    monkeypatch.setattr(cm_runner, "run_stream", fake_run_stream)

    asyncio.run(cm_runner.execute_cm_run("run-1"))

    assert captured["argv"] == ["ansible-lint", "."]


def test_execute_cm_run_times_out_as_a_failure(
    monkeypatch: pytest.MonkeyPatch, workspace: Path
):
    adapter = FakeCmAdapter()
    _seed_run(adapter)
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)
    monkeypatch.setattr(
        cm_runner,
        "run_stream",
        lambda *args, **kwargs: {"exit_code": -9, "timed_out": True, "output_tail": "partial"},
    )

    result = asyncio.run(cm_runner.execute_cm_run("run-1"))

    assert result["status"] == "failed"
    assert adapter.runs["run-1"]["error"] == "timeout"


# ---------------------------------------------------------------------------
# Celery glue: celery_worker._run_cm_with_events (event bus bridging)
# ---------------------------------------------------------------------------
#
# The workflow-engine package drags the whole agent/telemetry stack into this
# module's import graph, so the bus is stubbed at the sys.modules level for the
# duration of each test (restored by monkeypatch). What is UNDER TEST is the
# bridging contract itself: which events ride the run's Redis channel, in what
# order, and that a dead Redis degrades the live view instead of the run.


def _stub_event_bus(monkeypatch: pytest.MonkeyPatch, events: List[tuple], *, connect_boom: bool = False) -> None:
    class FakeConfig:
        @staticmethod
        def from_env() -> Any:
            return object()

    class FakeRedis:
        def __init__(self, config: Any = None) -> None:
            self.connected = False

        def connect(self) -> None:
            if connect_boom:
                raise ConnectionError("redis unreachable")
            self.connected = True

        def disconnect(self) -> None:
            self.connected = False

    class FakeEvent:
        def __init__(self, event_type: Any, session_id: str, data: Optional[Dict[str, Any]] = None) -> None:
            self.event_type = event_type
            self.session_id = session_id
            self.data = data or {}

    class FakeService:
        def __init__(self, redis_client: Any = None) -> None:
            pass

        def broadcast(self, event: Any) -> int:
            events.append((str(event.event_type), event.session_id, dict(event.data)))
            return 1

    class FakeEnum:
        STAGE_STARTED = "stage_started"
        STAGE_FINISHED = "stage_finished"
        LOG_ENTRY = "log_entry"
        SESSION_COMPLETE = "session_complete"
        SESSION_FAILED = "session_failed"

    package = type(sys)("modules.workflow_engine")
    config_module = type(sys)("modules.workflow_engine.config")
    config_module.WorkflowConfig = FakeConfig
    redis_module = type(sys)("modules.workflow_engine.redis_client")
    redis_module.RedisClient = FakeRedis
    broadcast_module = type(sys)("modules.workflow_engine.event_broadcast")
    broadcast_module.EventType = FakeEnum
    broadcast_module.EventBroadcastService = FakeService
    broadcast_module.WorkflowEvent = FakeEvent

    monkeypatch.setitem(sys.modules, "modules.workflow_engine", package)
    monkeypatch.setitem(sys.modules, "modules.workflow_engine.config", config_module)
    monkeypatch.setitem(sys.modules, "modules.workflow_engine.redis_client", redis_module)
    monkeypatch.setitem(sys.modules, "modules.workflow_engine.event_broadcast", broadcast_module)


def test_celery_glue_narrates_a_successful_run_on_the_run_channel(monkeypatch: pytest.MonkeyPatch):
    import celery_worker

    events: List[tuple] = []
    _stub_event_bus(monkeypatch, events)

    async def fake_execute(run_id: str, on_event: Any = None) -> Dict[str, Any]:
        assert on_event is not None
        on_event("log", {"channel": "stderr", "line": "warning: deprecated module"})
        on_event("complete", {"run_id": run_id, "exit_code": 0})
        return {"run_id": run_id, "status": "succeeded", "exit_code": 0}

    monkeypatch.setattr(cm_runner, "execute_cm_run", fake_execute)

    summary = celery_worker._run_cm_with_events("cm_converge", "run-glue")

    assert summary["status"] == "succeeded"
    # Every frame rides session_id=run_id - the channel routers/ws_pipeline.py
    # already relays to /ws/{run_id}, which is why no WebSocket code changed.
    assert [(kind, session) for kind, session, _ in events] == [
        ("stage_started", "run-glue"),
        ("log_entry", "run-glue"),
        ("stage_finished", "run-glue"),
        ("session_complete", "run-glue"),
    ]
    assert events[1][2]["channel"] == "stderr"
    assert events[1][2]["stage"] == "cm_converge"


def test_celery_glue_publishes_session_failed_for_a_failed_run(monkeypatch: pytest.MonkeyPatch):
    import celery_worker

    events: List[tuple] = []
    _stub_event_bus(monkeypatch, events)

    async def fake_execute(run_id: str, on_event: Any = None) -> Dict[str, Any]:
        on_event("failed", {"run_id": run_id, "exit_code": 2, "error": "exit_2"})
        return {"run_id": run_id, "status": "failed", "exit_code": 2}

    monkeypatch.setattr(cm_runner, "execute_cm_run", fake_execute)

    celery_worker._run_cm_with_events("cm_verify", "run-glue")

    terminal = events[-1]
    assert terminal[0] == "session_failed"
    assert terminal[2]["error"] == "exit_2"


def test_celery_glue_still_runs_when_redis_is_unreachable(monkeypatch: pytest.MonkeyPatch):
    import celery_worker

    events: List[tuple] = []
    _stub_event_bus(monkeypatch, events, connect_boom=True)

    async def fake_execute(run_id: str, on_event: Any = None) -> Dict[str, Any]:
        # No narration available - the run itself must proceed unaffected.
        assert on_event is None
        return {"run_id": run_id, "status": "succeeded", "exit_code": 0}

    monkeypatch.setattr(cm_runner, "execute_cm_run", fake_execute)

    summary = celery_worker._run_cm_with_events("cm_converge", "run-glue")

    assert summary["status"] == "succeeded"
    assert events == []


def test_celery_glue_turns_a_crash_into_a_reported_failure(monkeypatch: pytest.MonkeyPatch):
    import celery_worker

    events: List[tuple] = []
    _stub_event_bus(monkeypatch, events)

    async def exploding(run_id: str, on_event: Any = None) -> Dict[str, Any]:
        raise RuntimeError("executor exploded")

    monkeypatch.setattr(cm_runner, "execute_cm_run", exploding)

    summary = celery_worker._run_cm_with_events("cm_converge", "run-glue")

    assert summary["status"] == "failed"
    assert "exploded" in summary["error"]
    assert events[-1][0] == "session_failed"


# ---------------------------------------------------------------------------
# Task registration contract (names, queue routing, retry posture)
# ---------------------------------------------------------------------------


def test_both_cm_tasks_exist_and_route_to_the_cm_queue():
    from celery_worker import celery_app

    assert "celery_worker.cm_converge" in celery_app.tasks
    assert "celery_worker.cm_verify" in celery_app.tasks
    routes = celery_app.conf.task_routes or {}
    assert routes["celery_worker.cm_converge"] == {"queue": "cm"}
    assert routes["celery_worker.cm_verify"] == {"queue": "cm"}


def test_converge_never_retries_but_verify_does():
    """Mutating runs must not blind-retry; idempotent checks may."""
    from celery_worker import celery_app

    assert celery_app.tasks["celery_worker.cm_converge"].max_retries == 0
    assert celery_app.tasks["celery_worker.cm_verify"].max_retries == 2


def test_migration_017_defines_both_tables_idempotently():
    text = (BACKEND_ROOT / "migrations" / "versions" / "017_cm_bindings_runs.py").read_text(
        encoding="utf-8"
    )

    assert "CREATE TABLE IF NOT EXISTS cm_bindings" in text
    assert "CREATE TABLE IF NOT EXISTS cm_runs" in text
    assert "CREATE INDEX IF NOT EXISTS ix_cm_runs_project_created" in text
    assert "pg_constraint" in text  # CHECK constraints have no IF NOT EXISTS form
    assert "uq_cm_bindings_project_name" in text
    assert 'down_revision = "016"' in text


# ---------------------------------------------------------------------------
# F1.5 - PUT /api/cm/{project_id}/bindings/{binding_id}
# ---------------------------------------------------------------------------


def test_put_updates_repository_coordinates_and_inventory_mode(
    client: TestClient, adapter: FakeCmAdapter
):
    adapter.seed_binding(id="bind-1")

    response = client.put(
        f"/api/cm/{PROJECT}/bindings/bind-1",
        json={
            "repo_url": "https://gitea.internal/ops/web-stack.git",
            "repo_branch": "release",
            "repo_subdir": "ansible",
            "inventory_mode": "manual",
            "secret_ref": "kv/iacgenie/prod",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["updated"] is True
    binding = body["binding"]
    assert binding["repo_url"] == "https://gitea.internal/ops/web-stack.git"
    assert binding["repo_branch"] == "release"
    assert binding["repo_subdir"] == "ansible"
    assert binding["inventory_mode"] == "manual"
    # Paths only, never values (house rule) - and the stored row agrees.
    assert binding["secret_ref"] == "kv/iacgenie/prod"
    assert adapter.bindings["bind-1"]["inventory_mode"] == "manual"
    update_sql = next(sql for sql in adapter.statements if sql.startswith("UPDATE cm_bindings"))
    assert "updated_at = CURRENT_TIMESTAMP" in update_sql
    assert "repo_url = %(repo_url)s" in update_sql


def test_put_blanks_normalize_to_none_instead_of_empty_strings(
    client: TestClient, adapter: FakeCmAdapter
):
    adapter.seed_binding(
        id="bind-1",
        repo_url="https://gitea.internal/ops/web-stack.git",
        repo_branch="main",
    )

    response = client.put(
        f"/api/cm/{PROJECT}/bindings/bind-1",
        json={"repo_url": "   ", "repo_branch": ""},
    )

    assert response.status_code == 200, response.text
    binding = response.json()["binding"]
    assert binding["repo_url"] is None
    assert binding["repo_branch"] is None
    # Untouched coordinate survives a patch that never mentions it.
    assert binding["repo_subdir"] is None


def test_put_leaves_unmentioned_columns_alone(client: TestClient, adapter: FakeCmAdapter):
    adapter.seed_binding(
        id="bind-1",
        repo_url="https://gitea.internal/ops/web-stack.git",
        repo_branch="main",
        repo_subdir="ansible",
    )

    response = client.put(f"/api/cm/{PROJECT}/bindings/bind-1", json={"repo_branch": "hotfix"})

    assert response.status_code == 200, response.text
    binding = response.json()["binding"]
    assert binding["repo_branch"] == "hotfix"
    assert binding["repo_url"] == "https://gitea.internal/ops/web-stack.git"
    assert binding["repo_subdir"] == "ansible"


def test_put_of_a_foreign_binding_is_a_404_that_discloses_nothing(
    client: TestClient, adapter: FakeCmAdapter
):
    adapter.seed_binding(id="bind-other", project_id="proj-other")

    response = client.put(
        f"/api/cm/{PROJECT}/bindings/bind-other",
        json={"repo_url": "https://gitea.internal/ops/web-stack.git"},
    )

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "BINDING_NOT_FOUND"


def test_put_rejects_an_argv_outside_the_tool_allowlist(
    client: TestClient, adapter: FakeCmAdapter
):
    adapter.seed_binding(id="bind-1", cm_type="ansible")

    response = client.put(
        f"/api/cm/{PROJECT}/bindings/bind-1",
        json={"config": {"argv": ["rm", "-rf", "/"]}},
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "ARGV_NOT_ALLOWED"
    # Nothing was written: validation precedes the statement.
    assert not any(sql.startswith("UPDATE cm_bindings") for sql in adapter.statements)


def test_put_requires_a_cm_manager(client: TestClient, adapter: FakeCmAdapter):
    adapter.manager = False
    viewer_client = TestClient(_build_app(adapter, VIEWER))
    adapter.seed_binding(id="bind-1")

    response = viewer_client.put(
        f"/api/cm/{PROJECT}/bindings/bind-1",
        json={"repo_url": "https://gitea.internal/ops/web-stack.git"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "CM_MANAGER_REQUIRED"


def test_put_rejects_an_uncloneable_repo_url(client: TestClient, adapter: FakeCmAdapter):
    adapter.seed_binding(id="bind-1")

    response = client.put(
        f"/api/cm/{PROJECT}/bindings/bind-1",
        json={"repo_url": "ftp://gitea.internal/ops/web-stack.git"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "REPO_URL_INVALID"


# ---------------------------------------------------------------------------
# F1.5 - BindingCreate carries the coordinates too
# ---------------------------------------------------------------------------


def test_create_accepts_and_echoes_the_repository_coordinates(client: TestClient):
    response = client.post(
        f"/api/cm/{PROJECT}/bindings",
        json={
            "name": "pipeline",
            "cm_type": "ansible",
            "repo_url": "https://gitea.internal/ops/web-stack.git",
            "repo_branch": "main",
            "repo_subdir": "ansible",
            "inventory_mode": "manual",
        },
    )

    assert response.status_code == 201, response.text
    binding = response.json()["binding"]
    assert binding["repo_url"] == "https://gitea.internal/ops/web-stack.git"
    assert binding["repo_branch"] == "main"
    assert binding["repo_subdir"] == "ansible"
    assert binding["inventory_mode"] == "manual"


def test_create_defaults_inventory_mode_and_nulls_blank_coordinates(client: TestClient):
    response = client.post(
        f"/api/cm/{PROJECT}/bindings",
        json={"name": "pipeline", "cm_type": "chef", "repo_url": "  "},
    )

    assert response.status_code == 201, response.text
    binding = response.json()["binding"]
    assert binding["repo_url"] is None
    assert binding["inventory_mode"] == "tofu_outputs"


def test_binding_view_carries_the_four_f15_columns():
    row = (
        "bind-1",
        PROJECT,
        "pipeline",
        "ansible",
        "{}",
        "{}",
        None,
        True,
        "https://gitea.internal/ops/web-stack.git",
        "main",
        "ansible",
        "manual",
        "uid-owner",
        None,
        None,
    )

    view = cm._binding_view(row)

    assert view["repo_url"] == "https://gitea.internal/ops/web-stack.git"
    assert view["repo_branch"] == "main"
    assert view["repo_subdir"] == "ansible"
    assert view["inventory_mode"] == "manual"


def test_binding_column_tuples_agree_across_the_two_readers():
    """routers.cm and services.cm_stages read the SAME table through two doors."""
    from services import cm_stages

    assert cm._BINDING_COLUMNS == cm_stages.BINDING_COLUMNS


# ---------------------------------------------------------------------------
# F1.5 - GET /api/cm/gitea/status
# ---------------------------------------------------------------------------


def test_gitea_status_reports_configuration_without_the_token(monkeypatch: pytest.MonkeyPatch):
    from services import gitea_client

    # The real ``_base_url`` trims the trailing slash; mimic that faithfully.
    monkeypatch.setattr(gitea_client, "_base_url", lambda: "https://gitea.internal")
    monkeypatch.setattr(gitea_client, "_token", lambda: "super-secret-token")

    response = TestClient(_build_app(FakeCmAdapter())).get("/api/cm/gitea/status")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["url"] == "https://gitea.internal"
    assert "super-secret-token" not in response.text


def test_gitea_status_is_honest_when_the_forge_is_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
):
    # Env-only configuration: the module reads GITEA_URL/GITEA_TOKEN per call.
    monkeypatch.delenv("GITEA_URL", raising=False)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)

    response = TestClient(_build_app(None)).get("/api/cm/gitea/status")

    assert response.status_code == 200, response.text
    assert response.json() == {"configured": False, "url": None}


# ---------------------------------------------------------------------------
# F1.5 - POST /api/cm/{project_id}/repo-check
# ---------------------------------------------------------------------------


def _fake_fetch_raw(found_paths, monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    """Stand in for ``gitea_client.fetch_raw``; records every probe made."""
    from services import gitea_client

    probes: List[tuple] = []

    async def fake_fetch_raw(repo: str, branch: str, path: str):
        probes.append((repo, branch, path))
        return "playbook body" if path in found_paths else None

    monkeypatch.setattr(gitea_client, "configured", lambda: True)
    monkeypatch.setattr(gitea_client, "fetch_raw", fake_fetch_raw)
    return probes


def test_repo_check_reports_every_probe_when_the_playbook_exists(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    probes = _fake_fetch_raw({"ansible/site.yml"}, monkeypatch)

    response = client.post(
        f"/api/cm/{PROJECT}/repo-check",
        json={
            "repo_url": "https://gitea.internal/ops/web-stack.git",
            "repo_branch": "release",
            "repo_subdir": "ansible",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["probed"][0] == {"path": "ansible/site.yml", "found": True}
    assert [entry["found"] for entry in body["probed"]] == [True, False, False, False]
    assert body["checked_at"]
    # The ladder is the runner's own, and the slug lost its host and .git suffix.
    assert [path for _, _, path in probes] == [
        "ansible/site.yml",
        "ansible/playbook.yml",
        "ansible/web-stack.yml",
        "site.yml",
    ]
    assert probes[0][0] == "ops/web-stack"
    assert probes[0][1] == "release"


def test_repo_check_answers_an_honest_negative_when_nothing_matches(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    _fake_fetch_raw(set(), monkeypatch)

    response = client.post(
        f"/api/cm/{PROJECT}/repo-check",
        json={"repo_url": "https://gitea.internal/ops/empty-repo"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False
    assert body["probed"]
    assert all(entry["found"] is False for entry in body["probed"])
    # No subdirectory: the repo-root fallback is probed exactly once.
    assert [entry["path"] for entry in body["probed"]] == [
        "site.yml",
        "playbook.yml",
        "empty-repo.yml",
    ]


def test_repo_check_without_a_configured_forge_is_a_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    from services import gitea_client

    monkeypatch.setattr(gitea_client, "configured", lambda: False)

    response = client.post(
        f"/api/cm/{PROJECT}/repo-check",
        json={"repo_url": "https://gitea.internal/ops/web-stack.git"},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "GITEA_UNAVAILABLE"


def test_repo_check_rejects_a_blank_or_unparseable_url(client: TestClient):
    blank = client.post(f"/api/cm/{PROJECT}/repo-check", json={"repo_url": ""})
    assert blank.status_code == 422

    unparseable = client.post(
        f"/api/cm/{PROJECT}/repo-check", json={"repo_url": "https://gitea.internal"}
    )
    assert unparseable.status_code == 422
    assert unparseable.json()["detail"]["code"] == "REPO_URL_INVALID"


# ---------------------------------------------------------------------------
# F1.5 - migration 024 (repository coordinates on cm_bindings)
# ---------------------------------------------------------------------------


def test_migration_024_adds_the_repository_coordinates_idempotently():
    text = (
        BACKEND_ROOT / "migrations" / "versions" / "024_cm_repo_binding.py"
    ).read_text(encoding="utf-8")

    for column in ("repo_url", "repo_branch", "repo_subdir", "inventory_mode"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in text
    assert "pg_constraint" in text  # CHECK constraints have no IF NOT EXISTS form
    assert "ck_cm_bindings_inventory_mode" in text
    assert "'tofu_outputs', 'manual'" in text
    assert 'down_revision = "022"' in text
