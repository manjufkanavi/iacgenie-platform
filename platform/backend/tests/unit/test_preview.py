# SPDX-License-Identifier: MPL-2.0
"""F1.4 uniform preview service + fidelity badges — router/service tests (no DB, no docker).

Strategy cloned from ``tests/unit/test_cm_api.py``:

  * SPEC-MATRIX half — pure-function tests over :mod:`services.preview`: the
    mechanism table must stay internally consistent (closed vocabularies,
    allowlisted defaults, caveats on every advisory tier) and the parsers must
    answer with OBSERVED numbers or ``{"parsed": False}`` — never estimates;
  * ENDPOINT half — a minimal FastAPI app carrying only :mod:`routers.cm`,
    with ``verify_access_token`` / ``get_cm_adapter`` overridden and
    ``cm_runner.run_stream`` replaced, so no JWT machinery, no database and no
    docker daemon enter a unit test.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_preview.py -q
"""

import json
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
from services import cm_runner, preview  # noqa: E402

ADMIN = {"uid": "uid-owner", "email": "owner@example.com", "role": "owner"}
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}

PROJECT = "proj-1"
BASE_TIME = datetime(2026, 12, 1, 12, 0, 0)

EXPECTED_MECHANISMS = {
    "tofu_plan",
    "ansible_check_diff",
    "chef_why_run",
    "chef_inspec_verify",
    "puppet_bolt_noop",
    "puppet_facts",
}

BINDING_COLUMNS = (
    "id",
    "project_id",
    "name",
    "cm_type",
    "inventory",
    "config",
    "secret_ref",
    "enabled",
    # F1.5 (migration 024) - tracks routers.cm._BINDING_COLUMNS.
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

# ---------------------------------------------------------------------------
# Parser goldens (realistic-but-small tool output)
# ---------------------------------------------------------------------------

ANSIBLE_SAMPLE = """\
PLAY [deploy web tier] *********************************************************

TASK [template motd] ***********************************************************
changed: [web1]

PLAY RECAP *********************************************************************
web1                         : ok=2    changed=1    unreachable=0    failed=0    skipped=0    rescued=0    ignored=0
"""

ANSIBLE_CLEAN_SAMPLE = """\
PLAY RECAP *********************************************************************
web1                         : ok=2    changed=0    unreachable=0    failed=0    skipped=1    rescued=0    ignored=0
web2                         : ok=2    changed=0    unreachable=0    failed=0    skipped=0    rescued=0    ignored=0
"""

INSPEC_SAMPLE = """\
Profile: iacgenie-hardening
    ssh-disallow-root: SSH root login is prohibited (1 passed)
    banner: MOTD present (1 passed)

       >> Test Summary: **4 passed**, **1 failed**, **2 skipped** over 3 resources
       Finished in 0.62 seconds
"""

BOLT_SAMPLE = """\
Running plan: iacgenie_configure
 + Node web1: noop change detected (/etc/motd)
 + Node web2: noop change detected (/etc/hosts)
Successful on 2 nodes: web1, web2
Failed on 0 nodes
{"status": "success", "node": "web1"}
"""

FACTER_SAMPLE = (
    '{"certnames": ["web1.example", "web2.example"], "kernel": "Linux",'
    ' "fqdn": "web1.example"}'
)

WHYRUN_SAMPLE = """\
Why-Run Mode: resolving attributes from attributes.json
Resource Type[file][/etc/motd]: why-run would defer action create
Chef Infra Client run completed in 1.23 seconds (why-run mode)
"""

GARBAGE = "docker: Cannot connect to the Docker daemon at unix:///var/run/docker.sock."


# ---------------------------------------------------------------------------
# Doubles (pattern-cloned from tests/unit/test_cm_api.py)
# ---------------------------------------------------------------------------


class FakePreviewAdapter:
    """Just enough SQL for the F1.4 preview paths (bindings, runs, cm_tool)."""

    def __init__(self, *, manager: bool = True, cm_tool: Optional[str] = "ansible") -> None:
        self.bindings: Dict[str, Dict[str, Any]] = {}
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.statements: List[str] = []
        self.manager = manager
        self.cm_tool = cm_tool
        self._clock = BASE_TIME

    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        return {"id": project_id, "owner": uid} if self.manager else None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        if self.manager:
            return [{"user_id": uid, "role": "owner", "email": ADMIN["email"]}]
        return [{"user_id": "uid-somebody-else", "role": "admin", "email": "x@example.com"}]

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

        if statement.startswith("SELECT cm_tool FROM projects"):
            if self.cm_tool is None:
                return []
            return [(self.cm_tool,)]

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

        if statement.startswith(
            "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, "
            "enabled, repo_url, repo_branch, repo_subdir, inventory_mode, "
            "created_by, created_at, updated_at FROM cm_bindings "
            "WHERE project_id = %(project_id)s AND enabled = TRUE"
        ):
            rows = [
                binding
                for binding in self.bindings.values()
                if binding["project_id"] == params["project_id"] and binding["enabled"]
            ]
            return [self._binding_tuple(row) for row in rows]

        if statement.startswith("INSERT INTO cm_runs"):
            row = {
                "id": params["id"],
                "project_id": params["project_id"],
                "binding_id": params["binding_id"],
                "kind": params["kind"],
                "mechanism": params.get("mechanism"),
                "status": params["status"],
                "image": None,
                "argv": None,
                "exit_code": None,
                "summary": None,
                "log_tail": None,
                "celery_task_id": params["celery_task_id"],
                "error": None,
                "created_by": params["created_by"],
                "started_at": None,
                "finished_at": None,
                "created_at": self._tick(),
            }
            self.runs[row["id"]] = row
            return [self._run_tuple(row)]

        if statement.startswith("UPDATE cm_runs SET image ="):
            run = self.runs.get(params["run_id"])
            if run is not None:
                run["image"] = params["image"]
                run["argv"] = params["argv"]
            return []

        if statement.startswith("UPDATE cm_runs SET status ="):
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

        raise AssertionError(f"unexpected SQL: {statement}")

    def _binding_tuple(self, row: Dict[str, Any]) -> tuple:
        return tuple(row[column] for column in BINDING_COLUMNS)

    def _run_tuple(self, row: Dict[str, Any]) -> tuple:
        return tuple(row.get(column) for column in RUN_COLUMNS)

    def seed_binding(self, **overrides: Any) -> Dict[str, Any]:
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


class StubTofuInspector:
    """Stands in for routers.tofu.get_runner()'s product in delegation tests."""

    def __init__(self, plan: Any, error: Optional[Exception] = None) -> None:
        self.plan = plan
        self.error = error
        self.seen_sessions: List[str] = []

    async def show_plan_json(self, session_id: str) -> Optional[Dict[str, Any]]:
        self.seen_sessions.append(session_id)
        if self.error is not None:
            raise self.error
        return self.plan


def _build_app(adapter: Any, user: Optional[Dict[str, Any]] = None) -> FastAPI:
    app = FastAPI()
    app.include_router(cm.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or ADMIN)
    app.dependency_overrides[cm.get_cm_adapter] = lambda: adapter
    return app


@pytest.fixture()
def adapter() -> FakePreviewAdapter:
    return FakePreviewAdapter()


@pytest.fixture()
def client(adapter: FakePreviewAdapter) -> TestClient:
    return TestClient(_build_app(adapter))


@pytest.fixture()
def workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cm"
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("IACGENIE_RUNNER_VERSION", "1.0.0")
    return root


@pytest.fixture()
def pinned_image(monkeypatch: pytest.MonkeyPatch) -> str:
    """Deterministic image tag - the pin itself is covered in test_cm_runner."""
    monkeypatch.setattr(cm_runner, "resolve_image", lambda _tool: "iacgenie-runner-cm:test-pin")
    return "iacgenie-runner-cm:test-pin"


def _record_run_stream(monkeypatch: pytest.MonkeyPatch, output: str, exit_code: int = 0) -> Dict[str, Any]:
    seen: Dict[str, Any] = {}

    def fake_run_stream(image, argv, cwd, env, timeout_seconds, on_line):
        seen.update(
            {"image": image, "argv": list(argv), "cwd": cwd, "env": env, "timeout": timeout_seconds}
        )
        return {"exit_code": exit_code, "timed_out": False, "output_tail": output}

    monkeypatch.setattr(cm_runner, "run_stream", fake_run_stream)
    return seen


# ---------------------------------------------------------------------------
# Service layer: the mechanism table is a CONTRACT, not a suggestion
# ---------------------------------------------------------------------------


def test_mechanism_table_is_complete_and_unique():
    assert set(preview.PREVIEW_MECHANISMS) == EXPECTED_MECHANISMS

    filed = {mid for ids in preview.MECHANISMS_BY_TOOL.values() for mid in ids}
    assert filed == EXPECTED_MECHANISMS - {"tofu_plan"}  # tofu is pointer-shaped
    for tool, ids in preview.MECHANISMS_BY_TOOL.items():
        assert len(ids) == len(set(ids)), f"duplicate mechanism under {tool}"
        for mid in ids:
            assert preview.PREVIEW_MECHANISMS[mid].tool == tool


def test_every_runnable_default_vector_is_allowlisted():
    """Fail-fast contract: the table may only propose what the images ship."""
    for mechanism in preview.PREVIEW_MECHANISMS.values():
        if not mechanism.argv:
            assert mechanism.id == "tofu_plan", "only the delegated mechanism has no argv"
            continue
        program = cm_runner._basename(mechanism.argv[0])
        assert program in cm_runner.ARGV_ALLOWLIST[mechanism.tool]


def test_advisory_mechanisms_always_carry_a_caveat():
    for mechanism in preview.PREVIEW_MECHANISMS.values():
        if mechanism.fidelity == "advisory":
            assert (mechanism.caveat or "").strip(), f"{mechanism.id} hides its uncertainty"


def test_tiers_and_roles_use_the_closed_vocabularies():
    for mechanism in preview.PREVIEW_MECHANISMS.values():
        assert mechanism.fidelity in preview.FIDELITY_TIERS
        assert mechanism.role in ("prediction", "verification", "enrichment")


def test_get_mechanism_rejects_unknown_ids():
    assert issubclass(preview.PreviewUnknownMechanism, ValueError)

    with pytest.raises(preview.PreviewUnknownMechanism):
        preview.get_mechanism("terraform_apply")
    with pytest.raises(preview.PreviewUnknownMechanism):
        preview.get_mechanism("")


def test_mechanisms_for_tool_orders_predictions_first():
    assert [m.id for m in preview.mechanisms_for_tool("chef")] == [
        "chef_why_run",
        "chef_inspec_verify",
    ]
    assert [m.id for m in preview.mechanisms_for_tool("puppet")] == [
        "puppet_bolt_noop",
        "puppet_facts",
    ]
    assert preview.mechanisms_for_tool("saltstack") == []


def test_spec_matrix_points_at_tofu_and_follows_enabled_bindings():
    bindings = [
        {"id": "b1", "cm_type": "ansible", "enabled": True},
        {"id": "b2", "cm_type": "chef", "enabled": False},
    ]

    matrix = preview.spec_matrix("ansible", bindings)
    by_id = {entry["mechanism_id"]: entry for entry in matrix}

    assert set(by_id) == {"tofu_plan", "ansible_check_diff"}  # disabled chef => nothing
    tofu = by_id["tofu_plan"]
    assert tofu["executable"] is False
    assert tofu["delegate"] == preview.TOFU_PLAN_DELEGATE_TEMPLATE
    assert tofu["fidelity"]["tier"] == "authoritative"
    ansible = by_id["ansible_check_diff"]
    assert ansible["executable"] is True
    assert ansible["binding_ids"] == ["b1"]
    assert ansible["fidelity"]["tier"] == "good"


def test_spec_matrix_falls_back_to_the_project_cm_tool():
    matrix = preview.spec_matrix("chef", [])

    assert {entry["mechanism_id"] for entry in matrix} == {
        "tofu_plan",
        "chef_why_run",
        "chef_inspec_verify",
    }
    assert all(entry["binding_ids"] == [] for entry in matrix if entry["mechanism_id"] != "tofu_plan")


def test_spec_matrix_flags_the_inspec_gap():
    """A badge promises TRUST; ``cli_available`` promises RUNNABILITY - both needed.

    The chef image is library-only (card t_60410efb), so the inspec-backed
    verification mechanism is advertised honestly as unavailable instead of
    inviting an operator to press a button that can only fail inside a container.
    """
    matrix = preview.spec_matrix("chef", [{"id": "b1", "cm_type": "chef", "enabled": True}])
    by_id = {entry["mechanism_id"]: entry for entry in matrix}

    # Delegated: nothing is spawned here, so there is no CLI verdict to give.
    assert by_id["tofu_plan"]["cli_available"] is None
    assert by_id["tofu_plan"]["cli_gap"] is None
    # chef-client IS bundled - the advisory why-run preview stays runnable.
    assert by_id["chef_why_run"]["cli_available"] is True
    assert by_id["chef_why_run"]["cli_gap"] is None
    # inspec is NOT: the gap must name the program and say what to do about it.
    assert by_id["chef_inspec_verify"]["cli_available"] is False
    assert "inspec" in by_id["chef_inspec_verify"]["cli_gap"]


def test_spec_matrix_ansible_and_puppet_have_no_gaps():
    """Counter-case: the other two pinned images ship every program they advertise."""
    ansible_binding = [{"id": "b1", "cm_type": "ansible", "enabled": True}]
    puppet_binding = [{"id": "b1", "cm_type": "puppet", "enabled": True}]
    ansible = {e["mechanism_id"]: e for e in preview.spec_matrix("ansible", ansible_binding)}
    puppet = {e["mechanism_id"]: e for e in preview.spec_matrix("puppet", puppet_binding)}

    assert ansible["ansible_check_diff"]["cli_available"] is True
    assert ansible["ansible_check_diff"]["cli_gap"] is None
    assert puppet["puppet_bolt_noop"]["cli_available"] is True
    assert puppet["puppet_facts"]["cli_available"] is True
    assert all(entry["cli_gap"] is None for entry in [*ansible.values(), *puppet.values()])


def test_build_preview_argv_returns_the_documented_default_vectors():
    assert preview.build_preview_argv("ansible", "ansible_check_diff", None) == [
        "ansible-playbook", "site.yml", "-i", "inventory.ini", "--check", "--diff",
    ]
    assert preview.build_preview_argv("chef", "chef_why_run", None) == [
        "chef-client", "--once", "--why-run", "--json-attributes", "attributes.json",
    ]
    assert preview.build_preview_argv("chef", "chef_inspec_verify", None) == [
        "inspec", "exec", "profiles",
    ]
    assert preview.build_preview_argv("puppet", "puppet_bolt_noop", None) == [
        "bolt", "plan", "run", "iacgenie_configure", "--noop",
    ]
    assert preview.build_preview_argv("puppet", "puppet_facts", None) == ["facter", "--json"]


def test_build_preview_argv_override_flows_through_the_allowlist():
    sanitized = preview.build_preview_argv("ansible", "ansible_check_diff", ["ansible-lint", "."])
    assert sanitized == ["ansible-lint", "."]

    with pytest.raises(cm_runner.CmArgvRejected):
        preview.build_preview_argv("ansible", "ansible_check_diff", ["rm", "-rf", "/"])


def test_build_preview_argv_refuses_cross_tool_pairs_and_delegation():
    with pytest.raises(ValueError):
        preview.build_preview_argv("chef", "ansible_check_diff", None)
    with pytest.raises(ValueError):
        preview.build_preview_argv("ansible", "tofu_plan", None)


# ---------------------------------------------------------------------------
# Service layer: parser goldens (observed numbers, or admitted defeat)
# ---------------------------------------------------------------------------


def test_ansible_parser_scrapes_the_play_recap():
    summary = preview.parse_preview_output("ansible", "ansible_check_diff", ANSIBLE_SAMPLE)

    assert summary["parsed"] is True
    assert summary["recap"] == {
        "ok": 2, "changed": 1, "unreachable": 0, "failed": 0, "skipped": 0, "rescued": 0,
    }
    assert summary["changes_listed"] is True  # "changed: [web1]" is diff evidence


def test_ansible_parser_accumulates_multi_play_recaps():
    summary = preview.parse_preview_output("ansible", "ansible_check_diff", ANSIBLE_CLEAN_SAMPLE)

    assert summary["recap"]["ok"] == 4  # 2 + 2 across two recap lines
    assert summary["recap"]["skipped"] == 1
    assert summary["changes_listed"] is False


def test_inspec_parser_reads_the_test_summary():
    summary = preview.parse_preview_output("chef", "chef_inspec_verify", INSPEC_SAMPLE)

    assert summary == {"passed": 4, "failed": 1, "skipped": 2, "parsed": True}


def test_bolt_parser_mixes_json_events_and_text_tallies():
    summary = preview.parse_preview_output("puppet", "puppet_bolt_noop", BOLT_SAMPLE)

    assert summary["events_success"] == 3  # 1 JSON status + "Successful on 2 nodes"
    assert summary["events_failure"] == 0
    assert summary["noop_markers"] == 2
    assert summary["parsed"] is True


def test_facter_parser_counts_top_level_facts():
    summary = preview.parse_preview_output("puppet", "puppet_facts", FACTER_SAMPLE)

    assert summary["parsed"] is True
    assert summary["fact_count"] == 3
    assert summary["certnames"] == ["web1.example", "web2.example"]


def test_chef_why_run_parser_counts_verdict_lines():
    summary = preview.parse_preview_output("chef", "chef_why_run", WHYRUN_SAMPLE)

    assert summary == {"why_run_lines": 3, "parsed": True}


@pytest.mark.parametrize(
    ("cm_type", "mechanism_id"),
    [
        ("ansible", "ansible_check_diff"),
        ("chef", "chef_why_run"),
        ("chef", "chef_inspec_verify"),
        ("puppet", "puppet_bolt_noop"),
        ("puppet", "puppet_facts"),
    ],
)
def test_every_parser_admits_defeat_on_garbage(cm_type: str, mechanism_id: str):
    """No invented numbers: unparsable output is {'parsed': False}, full stop."""
    assert preview.parse_preview_output(cm_type, mechanism_id, GARBAGE) == {"parsed": False}
    assert preview.parse_preview_output(cm_type, mechanism_id, "") == {"parsed": False}


def test_parser_refuses_cross_tool_dispatch():
    assert preview.parse_preview_output("chef", "ansible_check_diff", ANSIBLE_SAMPLE) == {
        "parsed": False
    }


def test_fidelity_badge_carries_tier_presentation_and_caveat():
    badge = preview.fidelity_badge("chef_why_run")

    assert badge["tier"] == "advisory"
    assert badge["label"] == "Advisory"
    assert badge["color_hint"] == "amber"
    assert badge["caveat"] == preview.CHEF_WHY_RUN_CAVEAT
    assert set(preview.fidelity_badge("tofu_plan")) >= {"tier", "label", "color_hint", "blurb", "caveat"}


# ---------------------------------------------------------------------------
# GET /api/cm/{project_id}/preview-specs
# ---------------------------------------------------------------------------


def test_preview_specs_matrix_reflects_enabled_bindings(client: TestClient, adapter):
    adapter.seed_binding(id="b1", cm_type="ansible")
    adapter.seed_binding(id="b2", name="paused-chef", cm_type="chef", enabled=False)

    response = client.get(f"/api/cm/{PROJECT}/preview-specs")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["db_connected"] is True
    assert set(body["tiers"]) == set(preview.FIDELITY_TIERS)
    by_id = {entry["mechanism_id"]: entry for entry in body["matrix"]}
    assert set(by_id) == {"tofu_plan", "ansible_check_diff"}
    assert by_id["ansible_check_diff"]["binding_ids"] == ["b1"]


def test_preview_specs_degrade_without_a_database():
    plain = TestClient(_build_app(None))

    body = plain.get(f"/api/cm/{PROJECT}/preview-specs").json()

    assert body["matrix"] == []
    assert body["db_connected"] is False


# ---------------------------------------------------------------------------
# POST /api/cm/{project_id}/preview
# ---------------------------------------------------------------------------


def test_preview_executes_the_mechanism_records_the_row_and_badges(
    client: TestClient, adapter, workspace: Path, pinned_image: str, monkeypatch
):
    adapter.seed_binding(id="b1", inventory={"hosts": [{"hostname": "web1", "address": "10.0.0.5"}]})
    seen = _record_run_stream(monkeypatch, ANSIBLE_SAMPLE)

    response = client.post(
        f"/api/cm/{PROJECT}/preview",
        json={"binding_id": "b1", "mechanism": "ansible_check_diff"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["exit_code"] == 0
    assert body["mechanism"] == "ansible_check_diff"
    assert body["fidelity"]["tier"] == "good"
    assert body["preview_summary"]["recap"]["ok"] == 2
    assert body["argv"] == [
        "ansible-playbook", "site.yml", "-i", "inventory.ini", "--check", "--diff",
    ]
    assert body["image"] == pinned_image
    assert body["note"] == "Look-only preview; no remote state was mutated."

    # The execution really went through the pinned-image streaming path.
    assert seen["image"] == pinned_image
    assert seen["timeout"] == cm_runner.timeout_for_kind("preview")
    assert (seen["cwd"] / "inventory.ini").exists()

    run = next(iter(adapter.runs.values()))
    assert run["kind"] == "preview"
    assert run["mechanism"] == "ansible_check_diff"
    assert run["status"] == "succeeded"
    assert run["exit_code"] == 0
    summary = json.loads(run["summary"])
    assert summary["mechanism"] == "ansible_check_diff"
    assert summary["fidelity"]["tier"] == "good"
    assert summary["preview_summary"]["recap"]["ok"] == 2


def test_preview_advisory_note_repeats_the_caveat(
    client: TestClient, adapter, workspace: Path, pinned_image: str, monkeypatch
):
    adapter.seed_binding(id="b1", cm_type="chef")
    _record_run_stream(monkeypatch, WHYRUN_SAMPLE)

    body = client.post(
        f"/api/cm/{PROJECT}/preview", json={"binding_id": "b1", "mechanism": "chef_why_run"}
    ).json()

    assert body["fidelity"]["tier"] == "advisory"
    assert body["note"] == preview.CHEF_WHY_RUN_CAVEAT
    assert body["preview_summary"]["why_run_lines"] == 3
    run = next(iter(adapter.runs.values()))
    assert run["mechanism"] == "chef_why_run"


def test_preview_rejects_an_unknown_mechanism(client: TestClient, adapter):
    adapter.seed_binding(id="b1")

    response = client.post(
        f"/api/cm/{PROJECT}/preview", json={"binding_id": "b1", "mechanism": "terraform_apply"}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "UNKNOWN_MECHANISM"
    assert adapter.runs == {}


def test_preview_rejects_a_mechanism_from_another_tool(client: TestClient, adapter):
    adapter.seed_binding(id="b1", cm_type="ansible")

    response = client.post(
        f"/api/cm/{PROJECT}/preview", json={"binding_id": "b1", "mechanism": "chef_why_run"}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "MECHANISM_MISMATCH"
    assert adapter.runs == {}


def test_preview_tofu_plan_without_a_session_points_at_the_plan_api(client: TestClient, adapter):
    adapter.seed_binding(id="b1")

    response = client.post(
        f"/api/cm/{PROJECT}/preview", json={"binding_id": "b1", "mechanism": "tofu_plan"}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "USE_TOFU_PLAN_API"
    assert adapter.runs == {}  # nothing ran => nothing to audit


def test_preview_tofu_plan_with_a_session_delegates(
    client: TestClient, adapter, monkeypatch
):
    adapter.seed_binding(id="b1")
    plan = {"resource_summary": {"planned_add": 2}}
    inspector = StubTofuInspector(plan)
    monkeypatch.setattr(cm, "_tofu_plan_inspector", lambda: inspector)

    response = client.post(
        f"/api/cm/{PROJECT}/preview",
        json={"binding_id": "b1", "mechanism": "tofu_plan", "session_id": "sess-1"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["run_id"] is None
    assert body["ok"] is True
    assert body["plan"] == plan
    assert body["source"] == "tofu_show_json"
    assert body["fidelity"]["tier"] == "authoritative"
    assert inspector.seen_sessions == ["sess-1"]
    assert adapter.runs == {}  # delegated reads write no run rows


def test_preview_tofu_plan_invalid_session_is_a_structured_422(client: TestClient, adapter, monkeypatch):
    adapter.seed_binding(id="b1")
    inspector = StubTofuInspector(None, error=ValueError("invalid session id: '../etc'"))
    monkeypatch.setattr(cm, "_tofu_plan_inspector", lambda: inspector)

    response = client.post(
        f"/api/cm/{PROJECT}/preview",
        json={"binding_id": "b1", "mechanism": "tofu_plan", "session_id": "../etc"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "INVALID_SESSION_ID"


def test_preview_without_a_container_runtime_is_an_honest_503(
    client: TestClient, adapter, workspace: Path, monkeypatch
):
    adapter.seed_binding(id="b1")

    def no_runtime(image, argv, cwd, env, timeout_seconds, on_line):
        raise cm_runner.CmRuntimeError("docker CLI not found on PATH")

    monkeypatch.setattr(cm_runner, "run_stream", no_runtime)

    response = client.post(
        f"/api/cm/{PROJECT}/preview",
        json={"binding_id": "b1", "mechanism": "ansible_check_diff"},
    )

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "RUNTIME_UNAVAILABLE"
    run = next(iter(adapter.runs.values()))
    assert run["status"] == "failed"
    assert run["error"] == "runtime_unavailable"


def test_preview_rejects_an_argv_override_outside_the_allowlist(
    client: TestClient, adapter, workspace: Path, monkeypatch
):
    adapter.seed_binding(id="b1", config={"argv": ["rm", "-rf", "/"]})
    exploded = {"ran": False}

    def boom(*args, **kwargs):  # pragma: no cover - must never run
        exploded["ran"] = True
        return {}

    monkeypatch.setattr(cm_runner, "run_stream", boom)

    response = client.post(
        f"/api/cm/{PROJECT}/preview",
        json={"binding_id": "b1", "mechanism": "ansible_check_diff"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "ARGV_NOT_ALLOWED"
    assert exploded["ran"] is False
    run = next(iter(adapter.runs.values()))
    assert run["status"] == "failed"
    assert run["error"] == "argv_rejected"


def test_preview_mutations_need_a_database_connection():
    plain = TestClient(_build_app(None))

    response = plain.post(
        f"/api/cm/{PROJECT}/preview", json={"binding_id": "b", "mechanism": "ansible_check_diff"}
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "CM_NO_DATABASE"


def test_a_viewer_cannot_run_a_preview():
    outsider = TestClient(_build_app(FakePreviewAdapter(manager=False), user=VIEWER))

    response = outsider.post(
        f"/api/cm/{PROJECT}/preview", json={"binding_id": "b", "mechanism": "ansible_check_diff"}
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "CM_MANAGER_REQUIRED"


def test_new_preview_endpoints_demand_authentication():
    app = FastAPI()
    app.include_router(cm.router)
    plain = TestClient(app)

    assert plain.get(f"/api/cm/{PROJECT}/preview-specs").status_code in (401, 403)
    assert plain.post(
        f"/api/cm/{PROJECT}/preview", json={"binding_id": "b", "mechanism": "m"}
    ).status_code in (401, 403)
