# SPDX-License-Identifier: MPL-2.0
"""Card P4.3 ordered cross-layer remediation chain tests - offline.

Doubling strategy:
* Trigger detection + execution core: a SQL-emulating adapter double (dicts in,
  tolerant ``_row_map`` out) with recording seams for BOTH delegated executors
  (``chain_executor.execute_proposal_apply`` / ``chain_executor.execute_cm_run``),
  cloned from the ``test_remediation_apply.py`` fake-runner seam. Real-sandbox
  tests reuse the tmp_path WORKSPACE_ROOT pattern.
* Approval contract: TestClient + dependency_overrides harness cloned from
  ``test_approvals_api.py`` (its ``FakeApprovalsAdapter`` is SUBCLASSED to add
  the drift_events statements ``plan_chain`` issues - unexpected SQL still
  raises loudly in the parent).

Run with::

    cd platform/backend && env -u PYTHONPATH python3 -m pytest tests/unit/test_remediation_chain.py -q
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
from services.remediation import chain_executor  # noqa: E402
from services.remediation.apply_executor import rollback_proposal  # noqa: E402

PROJECT = "proj-1"
WORKSPACE = "ws-1"
PROPOSAL_ID = "p1"
CHAIN_ID = "chain-abc"

T_NOON = "2026-03-01T12:00:00Z"


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Event factories
# ---------------------------------------------------------------------------


def infra_event(event_id: str = "ie-1", *, detected: str = T_NOON, **overrides: Any) -> Dict[str, Any]:
    row = {
        "id": event_id,
        "project_id": PROJECT,
        "workspace_id": WORKSPACE,
        "source": "tofu",
        "status": "open",
        "resource_address": "aws_instance.web",
        "component_id": None,
        "target_refs": None,
        "detected_at": detected,
    }
    row.update(overrides)
    return row


_DEFAULT_REFS = object()


def config_event(
    event_id: str = "ce-1",
    *,
    source: str = "ansible",
    detected: str = "2026-03-01T13:00:00Z",
    refs: Any = _DEFAULT_REFS,
    **overrides: Any,
) -> Dict[str, Any]:
    row = {
        "id": event_id,
        "project_id": PROJECT,
        "workspace_id": WORKSPACE,
        "source": source,
        "status": "open",
        "resource_address": "/etc/nginx/nginx.conf",
        "component_id": "webcfg",
        "target_refs": (
            {"aws_instance.web": ["web-1"]} if refs is _DEFAULT_REFS else refs
        ),
        "detected_at": detected,
    }
    row.update(overrides)
    return row


def make_proposal(**overrides: Any) -> Dict[str, Any]:
    row = {
        "id": PROPOSAL_ID,
        "project_id": PROJECT,
        "drift_event_id": "ie-1",
        "status": "approved",
        "title": "Replace web instance",
        "diff_files_json": json.dumps(
            [{"path": "main.tf", "before": "old\n", "after": "new\n"}]
        ),
        "approved_by": "uid-approver",
        "approved_at": None,
        "updated_at": None,
    }
    row.update(overrides)
    return row


ANSIBLE_BINDING = {
    "id": "b-ansible",
    "name": "ansible-main",
    "cm_type": "ansible",
    "inventory": {},
}
CHEF_BINDING = {"id": "b-chef", "name": "chef-main", "cm_type": "chef", "inventory": {}}


# ---------------------------------------------------------------------------
# Adapter double
# ---------------------------------------------------------------------------


class ChainAdapter:
    """Emulates every statement chain_executor + the delegated apply executor issue."""

    def __init__(
        self,
        *,
        events: Optional[List[Dict[str, Any]]] = None,
        proposal: Optional[Dict[str, Any]] = None,
        bindings: Optional[List[Dict[str, Any]]] = None,
        explode: bool = False,
    ) -> None:
        self.events: Dict[str, Dict[str, Any]] = {e["id"]: dict(e) for e in (events or [])}
        self.proposal = dict(proposal) if proposal is not None else None
        self.bindings = [dict(b) for b in (bindings if bindings is not None else [ANSIBLE_BINDING])]
        self.explode = explode
        self.audit_entries: List[Dict[str, Any]] = []
        self.ledger_rows: List[Dict[str, Any]] = []
        self.run_inserts: List[Dict[str, Any]] = []
        self.statements: List[str] = []
        #: Unified trace for ordering proofs: adapter-side entries land here too.
        self.trace: List[tuple] = []

    async def create_audit_log(self, user_id: str, log: Dict[str, Any]) -> str:
        self.audit_entries.append({"user_id": user_id, **log})
        return f"audit-{len(self.audit_entries)}"

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    # -- helpers ---------------------------------------------------------------
    @staticmethod
    def _columns_of(statement: str) -> tuple:
        body = statement[len("SELECT "): statement.index(" FROM ")]
        return tuple(chunk.strip() for chunk in body.split(","))

    def _project(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        project = str(params.get("project_id") or "")
        return [e for e in self.events.values() if str(e.get("project_id")) == project]

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        if self.explode:
            raise RuntimeError("adapter exploded")

        # drift_events ------------------------------------------------------------
        if statement.startswith("SELECT ") and "FROM drift_events" in statement:
            if "WHERE id = %(event_id)s" in statement or "WHERE id = %(drift_event_id)s" in statement:
                event = self.events.get(str(params.get("event_id") or params.get("drift_event_id")))
                return [] if event is None else [dict(event)]
            if "source <> 'tofu'" in statement:
                return [
                    dict(e) for e in self._project(params) if str(e.get("source")) != "tofu"
                ]
            if "source = 'tofu'" in statement:
                return [dict(e) for e in self._project(params) if str(e.get("source")) == "tofu"]
            return [dict(e) for e in self._project(params)]

        # remediation_proposals ----------------------------------------------------
        if statement.startswith("SELECT ") and "FROM remediation_proposals" in statement:
            return [] if self.proposal is None else [dict(self.proposal)]
        if statement.startswith("UPDATE remediation_proposals SET status = 'applied'"):
            if self.proposal is not None and self.proposal.get("status") == "approved":
                self.proposal["status"] = "applied"
            return []
        if statement.startswith("UPDATE remediation_proposals SET status = 'rolled_back'"):
            if self.proposal is not None and self.proposal.get("status") == "applied":
                self.proposal["status"] = "rolled_back"
            return []

        # cm_bindings (read-only clone of routers/cm.py's inventory SELECT) --------
        if statement.startswith("SELECT ") and "FROM cm_bindings" in statement:
            return [
                dict(b)
                for b in self.bindings
                if str(params.get("project_id") or "") in ("", PROJECT)
            ]

        # cm_runs INSERT (chain-created runs only) ----------------------------------
        if statement.startswith("INSERT INTO cm_runs"):
            self.trace.append(("insert", str(params.get("kind"))))
            self.run_inserts.append(dict(params))
            return [{"id": params.get("id")}]

        # rollback_artifacts ledger (placeholders arrive SQLAlchemy-rewritten) ------
        if "COALESCE(MAX(artifact_seq)" in statement:
            return [{"next_seq": len(self.ledger_rows) + 1}]
        if statement.startswith("INSERT INTO rollback_artifacts"):
            self.ledger_rows.append(dict(params))
            return []
        if statement.startswith("INSERT INTO audit_logs"):
            self.audit_entries.append(
                {
                    "user_id": params.get("user_id"),
                    "action": params.get("action"),
                    "resource_type": params.get("resource_type"),
                    "resource_id": params.get("resource_id"),
                    "details": params.get("details"),
                }
            )
            return []
        raise AssertionError(f"unexpected SQL: {statement}")

    def actions(self) -> List[str]:
        return [entry.get("action") for entry in self.audit_entries]

    def run_by_id(self) -> Dict[str, Dict[str, Any]]:
        return {str(r["id"]): r for r in self.run_inserts}


class FakeRunner:
    """Stands in for services.tofu_runner.TofuRunner through the runner= seam."""

    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.calls: List[tuple] = []

    async def run(self, session_id: str, command: str, **kwargs: Any) -> Any:
        self.calls.append((session_id, command))
        return SimpleNamespace(
            ok=self.ok,
            stage=command,
            attempt=1,
            exit_code=0 if self.ok else 1,
            stdout_tail="Apply complete! Resources: 1 added." if self.ok else "",
            stderr_tail="" if self.ok else "Error: failed to apply",
            duration_ms=42,
            diagnostics=[],
            artifacts={},
        )


@pytest.fixture()
def sandbox(tmp_path: Path) -> Path:
    ws = tmp_path / WORKSPACE
    ws.mkdir()
    (ws / "main.tf").write_text("old\n", encoding="utf-8")
    (ws / "terraform.tfstate").write_text('{"version": 4}\n', encoding="utf-8")
    return tmp_path


def correlated_events() -> List[Dict[str, Any]]:
    return [infra_event(), config_event()]


# ---------------------------------------------------------------------------
# Recording doubles for the delegated executors
# ---------------------------------------------------------------------------


def patch_apply_ok(monkeypatch: pytest.MonkeyPatch, adapter: ChainAdapter) -> List[tuple]:
    async def fake_apply(adapter_: Any, pid: str, *, runner: Any = None, workspace_root: Any = None):
        adapter.trace.append(("apply", pid))
        return {"proposal_id": pid, "status": "applied", "artifact_id": "art-1"}

    monkeypatch.setattr(chain_executor, "execute_proposal_apply", fake_apply)
    return []


def patch_cm(monkeypatch: pytest.MonkeyPatch, adapter: ChainAdapter, *, fail_kinds=()) -> List[tuple]:
    async def fake_cm(run_id: str, **kwargs: Any):
        kind = adapter.run_by_id().get(str(run_id), {}).get("kind", "?")
        adapter.trace.append(("cm", kind))
        if kind in fail_kinds:
            return {"run_id": run_id, "status": "failed", "error": f"{kind} container died"}
        return {"run_id": run_id, "status": "succeeded"}

    monkeypatch.setattr(chain_executor, "execute_cm_run", fake_cm)
    return []


# ===========================================================================
# 1-7: Trigger detection (pure-ish, SQL double)
# ===========================================================================


def test_infra_anchor_with_correlated_config_event_derives_plan():
    adapter = ChainAdapter(events=correlated_events())
    plan = run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ie-1")))
    assert plan == {
        "infra_event_id": "ie-1",
        "primary_config_event_id": "ce-1",
        "config_event_ids": ["ce-1"],
        "cm_tool_hint": "ansible",
        "workspace_id": WORKSPACE,
    }


def test_config_event_outside_window_is_not_a_chain():
    late = config_event(detected="2026-03-02T13:00:00Z")  # 25h after the infra event
    adapter = ChainAdapter(events=[infra_event(), late])
    plan = run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ie-1")))
    assert plan is None


def test_waived_resolved_dismissed_config_events_never_join():
    for status in ("waived", "dismissed", "resolved"):
        adapter = ChainAdapter(
            events=[infra_event(), config_event(status=status)]
        )
        plan = run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ie-1")))
        assert plan is None, status


def test_config_anchor_collects_the_whole_group():
    infra = infra_event(detected=T_NOON)
    anchor = config_event("ce-1", detected="2026-03-01T13:00:00Z")
    sibling = config_event("ce-2", detected="2026-03-01T14:00:00Z")
    adapter = ChainAdapter(events=[infra, anchor, sibling])
    plan = run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ce-1")))
    assert plan is not None
    assert plan["infra_event_id"] == "ie-1"
    # Latest detected_at wins as primary; both disclosed.
    assert plan["primary_config_event_id"] == "ce-2"
    assert sorted(plan["config_event_ids"]) == ["ce-1", "ce-2"]
    assert plan["cm_tool_hint"] == "ansible"


def test_single_layer_in_both_directions_stays_legacy():
    # Infra anchor, no config events anywhere.
    adapter = ChainAdapter(events=[infra_event()])
    assert run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ie-1"))) is None
    # Config anchor, no infra events.
    adapter = ChainAdapter(events=[config_event()])
    assert run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ce-1"))) is None


def test_multiple_config_events_primary_is_latest_with_id_tiebreak():
    events = [
        infra_event(detected="2026-03-01T10:00:00Z"),
        config_event("ce-a", detected="2026-03-01T11:00:00Z"),
        config_event("ce-b", detected="2026-03-01T11:00:00Z"),  # tie with ce-a
        config_event("ce-c", detected="2026-03-01T12:30:00Z"),  # newest
    ]
    adapter = ChainAdapter(events=events)
    plan = run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ie-1")))
    assert plan["primary_config_event_id"] == "ce-c"
    assert plan["config_event_ids"] == ["ce-c", "ce-b", "ce-a"], "newest first, id tie-break"


def test_junk_cells_degrade_to_none_and_never_raise(tmp_path: Path):
    # Missing anchor row.
    adapter = ChainAdapter(events=[])
    assert run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ghost"))) is None
    # NULL target_refs -> not actionable, no correlation.
    adapter = ChainAdapter(events=[infra_event(), config_event(refs=None)])
    assert run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ie-1"))) is None
    # Garbage timestamp on the config event.
    adapter = ChainAdapter(events=[infra_event(), config_event(detected="not-a-time")])
    assert run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ie-1"))) is None
    # Unknown anchor source.
    adapter = ChainAdapter(events=[infra_event(source="mystery")])
    assert run(chain_executor.plan_chain(adapter, make_proposal(drift_event_id="ie-1"))) is None
    # Exploding adapter: containment doctrine.
    adapter = ChainAdapter(events=correlated_events(), explode=True)
    assert run(chain_executor.plan_chain(adapter, make_proposal())) is None
    # No drift_event_id at all.
    adapter = ChainAdapter(events=correlated_events())
    assert run(chain_executor.plan_chain(adapter, {})) is None


# ===========================================================================
# 8-14: Ordering + halt semantics (execution core)
# ===========================================================================


def test_ordering_proof_infra_then_converge_then_verify(monkeypatch: pytest.MonkeyPatch):
    adapter = ChainAdapter(events=correlated_events(), proposal=make_proposal())
    patch_apply_ok(monkeypatch, adapter)
    patch_cm(monkeypatch, adapter)

    summary = run(chain_executor.execute_chain(adapter, PROPOSAL_ID, chain_id=CHAIN_ID))

    assert summary["status"] == "completed"
    assert summary["chain_id"] == CHAIN_ID
    steps = {s["step"]: s for s in summary["steps"]}
    assert steps["infra_apply"]["status"] == "applied"
    assert steps["infra_apply"]["artifact_id"] == "art-1"
    assert steps["cm_converge"]["status"] == "succeeded"
    assert steps["cm_verify"]["status"] == "succeeded"
    # STRICT ordering: infra before converge, converge before verify; each CM
    # run only after ITS OWN insert.
    assert adapter.trace == [
        ("apply", PROPOSAL_ID),
        ("insert", "converge"),
        ("cm", "converge"),
        ("insert", "verify"),
        ("cm", "verify"),
    ]
    kinds = [r["kind"] for r in adapter.run_inserts]
    assert kinds == ["converge", "verify"]
    for row in adapter.run_inserts:
        assert row["mechanism"] == chain_executor.MECHANISM_ORDERED
        assert row["source_event_id"] == "ce-1"
        assert row["created_by"] == chain_executor.CREATED_BY_CHAIN
        assert row["celery_task_id"] is None
    assert chain_executor.ACTION_CHAIN_STEP_COMPLETED in adapter.actions()
    assert chain_executor.ACTION_CHAIN_COMPLETED in adapter.actions()


def test_halt_on_infra_failure_never_touches_cm_lane(sandbox: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = ChainAdapter(events=correlated_events(), proposal=make_proposal())
    cm_calls: List[str] = []

    async def forbidden_cm(run_id: str, **kwargs: Any):
        cm_calls.append(run_id)
        return {"run_id": run_id, "status": "succeeded"}

    monkeypatch.setattr(chain_executor, "execute_cm_run", forbidden_cm)

    summary = run(
        chain_executor.execute_chain(
            adapter, PROPOSAL_ID, chain_id=CHAIN_ID,
            runner=FakeRunner(ok=False), workspace_root=str(sandbox),
        )
    )

    assert summary["status"] == "halted"
    steps = {s["step"]: s for s in summary["steps"]}
    assert steps["infra_apply"]["status"] == "failed"
    assert steps["cm_converge"]["status"] == "halted"
    assert steps["cm_verify"]["status"] == "halted"
    assert adapter.run_inserts == [], "downstream cm_runs are NEVER inserted"
    assert cm_calls == [], "execute_cm_run is NEVER called on halt"
    assert chain_executor.ACTION_CHAIN_STEP_FAILED in adapter.actions()
    assert chain_executor.ACTION_CHAIN_HALTED in adapter.actions()
    assert chain_executor.ACTION_CHAIN_COMPLETED not in adapter.actions()
    assert adapter.proposal["status"] == "approved", "fail-closed: apply_executor left it alone"


def test_halt_on_converge_failure_never_inserts_verify(monkeypatch: pytest.MonkeyPatch):
    adapter = ChainAdapter(events=correlated_events(), proposal=make_proposal())
    patch_apply_ok(monkeypatch, adapter)
    patch_cm(monkeypatch, adapter, fail_kinds=("converge",))

    summary = run(chain_executor.execute_chain(adapter, PROPOSAL_ID, chain_id=CHAIN_ID))

    assert summary["status"] == "halted"
    kinds = [r["kind"] for r in adapter.run_inserts]
    assert kinds == ["converge"], "verify is NEVER inserted after a converge failure"
    assert adapter.trace[-1] == ("cm", "converge")
    steps = {s["step"]: s for s in summary["steps"]}
    assert steps["cm_verify"]["status"] == "halted"
    assert chain_executor.ACTION_CHAIN_HALTED in adapter.actions()
    assert chain_executor.ACTION_CHAIN_COMPLETED not in adapter.actions()


def test_verify_failure_is_terminal_and_disclosed(monkeypatch: pytest.MonkeyPatch):
    adapter = ChainAdapter(events=correlated_events(), proposal=make_proposal())
    patch_apply_ok(monkeypatch, adapter)
    patch_cm(monkeypatch, adapter, fail_kinds=("verify",))

    summary = run(chain_executor.execute_chain(adapter, PROPOSAL_ID, chain_id=CHAIN_ID))

    assert summary["status"] == "halted"
    steps = {s["step"]: s for s in summary["steps"]}
    assert steps["cm_converge"]["status"] == "succeeded"
    assert steps["cm_verify"]["status"] == "failed"
    assert [r["kind"] for r in adapter.run_inserts] == ["converge", "verify"]
    failed = [
        e for e in adapter.audit_entries
        if e.get("action") == chain_executor.ACTION_CHAIN_STEP_FAILED
    ]
    assert failed and "cm_verify" in json.dumps(failed[-1]["details"])
    assert chain_executor.ACTION_CHAIN_COMPLETED not in adapter.actions()


def test_stale_plan_skips_without_executing_anything(monkeypatch: pytest.MonkeyPatch):
    # The config event vanished between approve and execute (resolved).
    adapter = ChainAdapter(
        events=[infra_event(), config_event(status="resolved")],
        proposal=make_proposal(),
    )
    apply_calls: List[str] = []

    async def forbidden_apply(adapter_: Any, pid: str, **kwargs: Any):
        apply_calls.append(pid)
        return {"proposal_id": pid, "status": "applied"}

    monkeypatch.setattr(chain_executor, "execute_proposal_apply", forbidden_apply)
    patch_cm(monkeypatch, adapter)

    summary = run(chain_executor.execute_chain(adapter, PROPOSAL_ID, chain_id=CHAIN_ID))

    assert summary["status"] == "skipped"
    assert summary["error"] == "chain_unavailable_at_execution"
    assert apply_calls == [], "a stale chain NEVER executes a different chain"
    assert adapter.run_inserts == []
    halted = [e for e in adapter.audit_entries if e.get("action") == chain_executor.ACTION_CHAIN_HALTED]
    assert halted and halted[0]["details"]["reason"] == "chain_unavailable_at_execution"


def test_binding_ambiguity_refuses_before_any_insert(monkeypatch: pytest.MonkeyPatch):
    # Two enabled bindings, neither matching the derived tool hint.
    adapter = ChainAdapter(
        events=correlated_events(),
        proposal=make_proposal(),
        bindings=[ANSIBLE_BINDING, CHEF_BINDING],
    )
    patch_apply_ok(monkeypatch, adapter)
    patch_cm(monkeypatch, adapter)
    # Force an unresolvable hint: the anchor source is puppet, no puppet binding.
    adapter.events["ce-1"]["source"] = "puppet"

    summary = run(chain_executor.execute_chain(adapter, PROPOSAL_ID, chain_id=CHAIN_ID))

    assert summary["status"] == "halted"
    assert adapter.run_inserts == [], "refusal happens BEFORE any INSERT"
    steps = {s["step"]: s for s in summary["steps"]}
    assert steps["cm_converge"]["refusal_code"] == chain_executor.REFUSAL_BINDING_UNRESOLVED
    assert chain_executor.ACTION_CHAIN_STEP_FAILED in adapter.actions()
    assert chain_executor.ACTION_CHAIN_HALTED in adapter.actions()


def test_no_enabled_bindings_refuses_structured(monkeypatch: pytest.MonkeyPatch):
    adapter = ChainAdapter(
        events=correlated_events(), proposal=make_proposal(), bindings=[]
    )
    patch_apply_ok(monkeypatch, adapter)
    patch_cm(monkeypatch, adapter)

    summary = run(chain_executor.execute_chain(adapter, PROPOSAL_ID, chain_id=CHAIN_ID))

    assert summary["status"] == "halted"
    assert adapter.run_inserts == []
    steps = {s["step"]: s for s in summary["steps"]}
    assert steps["cm_converge"]["refusal_code"] == chain_executor.REFUSAL_NO_BINDINGS


def test_single_binding_fallback_is_allowed(monkeypatch: pytest.MonkeyPatch):
    # Single-tool project: no type match needed (mirrors routers/cm.py rules).
    adapter = ChainAdapter(
        events=correlated_events(), proposal=make_proposal(), bindings=[CHEF_BINDING]
    )
    patch_apply_ok(monkeypatch, adapter)
    patch_cm(monkeypatch, adapter)

    summary = run(chain_executor.execute_chain(adapter, PROPOSAL_ID, chain_id=CHAIN_ID))
    assert summary["status"] == "completed"
    assert adapter.run_inserts[0]["binding_id"] == "b-chef"


def test_rollback_preservation_triad_survives_a_completed_chain(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch
):
    """The chain NEVER consumes/marks/duplicates the pre_apply triad."""
    from services import rollback_artifacts as ra

    adapter = ChainAdapter(events=correlated_events(), proposal=make_proposal())
    patch_cm(monkeypatch, adapter)  # real apply runs; only CM steps are doubled

    summary = run(
        chain_executor.execute_chain(
            adapter, PROPOSAL_ID, chain_id=CHAIN_ID,
            runner=FakeRunner(), workspace_root=str(sandbox),
        )
    )
    assert summary["status"] == "completed"
    assert adapter.proposal["status"] == "applied"
    # Exactly ONE pre_apply capture, never consumed.
    pre_apply = [r for r in adapter.ledger_rows if r.get("purpose") == "pre_apply"]
    assert len(pre_apply) == 1
    assert not any("rolled_back_at" in sql for sql in adapter.statements), (
        "the chain must never mark artifacts consumed"
    )
    rollbacks = list((sandbox / "_rollbacks").rglob("manifest.json"))
    assert rollbacks, "the fs-mode triad is still on disk after the chain"

    # rollback_proposal keeps working AFTER a completed chain.
    calls: Dict[str, Any] = {"marked": []}
    artifact = {
        "id": "art-1", "purpose": "pre_apply", "state_present": True,
        "rolled_back_at": None, "session_id": WORKSPACE, "state_sha256": "deadbeef",
    }

    async def fake_list(**kwargs: Any):
        return [dict(artifact)]

    async def fake_capture(**kwargs: Any):
        return {"artifact_id": "safety-1"}

    async def fake_restore_state(row: Dict[str, Any], *, workspace_root: str):
        return {"restored": True, "verified": True}

    async def fake_restore_code(row: Dict[str, Any], *, workspace_root: str):
        return {"restored": ["main.tf"], "skipped": [], "wiped": 0}

    async def fake_mark(artifact_id: str, *, actor_uid: Any, adapter: Any = None):
        calls["marked"].append(artifact_id)
        return True

    monkeypatch.setattr(ra, "list_artifacts", fake_list)
    monkeypatch.setattr(ra, "capture_snapshot", fake_capture)
    monkeypatch.setattr(ra, "restore_state", fake_restore_state)
    monkeypatch.setattr(ra, "restore_code", fake_restore_code)
    monkeypatch.setattr(ra, "mark_rolled_back", fake_mark)

    result = run(
        rollback_proposal(adapter, PROPOSAL_ID, actor_uid="uid-owner", workspace_root=str(sandbox))
    )
    assert result["status"] == "rolled_back"
    assert calls["marked"] == ["art-1"]


def test_execute_chain_containment_never_raises():
    adapter = ChainAdapter(events=correlated_events(), explode=True)
    summary = run(chain_executor.execute_chain(adapter, PROPOSAL_ID, chain_id=CHAIN_ID))
    assert isinstance(summary, dict)
    assert summary["status"] in ("halted", "skipped")
    assert summary["chain_id"] == CHAIN_ID
    # Blank ids are a contained skip.
    summary = run(chain_executor.execute_chain(adapter, "  ", chain_id=""))
    assert summary["status"] == "skipped"


# ===========================================================================
# 15-19: Approval contract (TestClient, harness cloned from test_approvals_api)
# ===========================================================================

import routers.approvals as approvals  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from fastapi import APIRouter, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from tests.unit.test_approvals_api import (  # noqa: E402
    ADMIN,
    OWNER,
    VIEWER,
    WEDNESDAY_NOON,
    FakeApprovalsAdapter,
    _FrozenClock,
    build_client,
    seed_ready,
)


class ChainApprovalAdapter(FakeApprovalsAdapter):
    """Parent fake + the drift_events statements plan_chain issues."""

    def __init__(self, *, events: Optional[List[Dict[str, Any]]] = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.chain_events: Dict[str, Dict[str, Any]] = {e["id"]: dict(e) for e in (events or [])}

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        if statement.startswith("SELECT ") and "FROM drift_events" in statement:
            return self._drift_events(statement, params)
        return super()._handle(sql, params)

    def _drift_events(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        if "WHERE id = %(event_id)s" in statement:
            event = self.chain_events.get(str(params.get("event_id")))
            return [] if event is None else [dict(event)]
        project = str(params.get("project_id") or "")
        rows = [e for e in self.chain_events.values() if str(e.get("project_id")) == project]
        if "source <> 'tofu'" in statement:
            rows = [e for e in rows if str(e.get("source")) != "tofu"]
        elif "source = 'tofu'" in statement:
            rows = [e for e in rows if str(e.get("source")) == "tofu"]
        return [dict(e) for e in rows]


@pytest.fixture()
def freeze_clock(monkeypatch: pytest.MonkeyPatch):
    _FrozenClock.now = WEDNESDAY_NOON
    monkeypatch.setattr(approvals, "_utc_now", lambda: _FrozenClock.now)
    return _FrozenClock


@pytest.fixture(autouse=True)
def queue_recorders(monkeypatch: pytest.MonkeyPatch):
    """Keep unit runs broker-free AND record WHICH task was queued."""
    legacy: List[str] = []
    chains: List[tuple] = []
    monkeypatch.setattr(
        celery_worker.remediation_apply, "delay", lambda proposal_id: legacy.append(proposal_id)
    )
    monkeypatch.setattr(
        celery_worker.remediation_chain_apply,
        "delay",
        lambda proposal_id, chain_id: chains.append((proposal_id, chain_id)),
    )
    return {"legacy": legacy, "chains": chains}


def seed_chain_approval(adapter: ChainApprovalAdapter, events: Optional[List[Dict[str, Any]]] = None):
    row = seed_ready(adapter)
    adapter.proposals[row["id"]]["drift_event_id"] = "ie-1"
    return row


def test_legacy_approve_contract_is_byte_identical(freeze_clock, queue_recorders):
    adapter = ChainApprovalAdapter()
    seed_ready(adapter)
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/approve", json={})

    assert response.status_code == 200
    body = response.json()
    # EXACT legacy envelope - no chain key, ever.
    assert set(body.keys()) == {"item", "apply_queued", "decision"}
    assert queue_recorders["legacy"] == ["prop-1"], "remediation_apply queued exactly once"
    assert queue_recorders["chains"] == [], "zero chain tasks on the legacy path"
    assert not any(
        entry.get("resource_type") == chain_executor.RESOURCE_TYPE_CHAIN
        for entry in adapter.audit_entries
    ), "zero chain audits on the legacy path"
    assert adapter.proposals["prop-1"]["status"] == "approved"


def test_one_approval_chains_infra_converge_verify(freeze_clock, queue_recorders):
    adapter = ChainApprovalAdapter(events=correlated_events())
    seed_chain_approval(adapter)
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/approve", json={"ordered_chain": True})

    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {"item", "apply_queued", "decision", "chain"}
    chain = body["chain"]
    assert chain["steps"] == ["infra_apply", "cm_converge", "cm_verify"]
    chain_id = chain["chain_id"]
    assert chain_id
    # ONE approval = ONE chain: the chain task REPLACES the single apply.
    assert queue_recorders["chains"] == [("prop-1", chain_id)]
    assert queue_recorders["legacy"] == [], "remediation_apply must NOT also be queued"
    # Single decision row + the chain-approved audit carrying the step list.
    approvals_count = sum(
        1 for e in adapter.audit_entries
        if e.get("action") == approvals.ACTION_APPROVED
    )
    assert approvals_count == 1
    chain_audit = next(
        e for e in adapter.audit_entries
        if e.get("action") == chain_executor.ACTION_CHAIN_APPROVED
    )
    assert chain_audit["resource_type"] == chain_executor.RESOURCE_TYPE_CHAIN
    assert chain_audit["resource_id"] == chain_id
    assert chain_audit["details"]["steps"] == ["infra_apply", "cm_converge", "cm_verify"]
    assert chain_audit["details"]["config_event_ids"] == ["ce-1"]
    assert adapter.proposals["prop-1"]["status"] == "approved"


def test_ordered_chain_without_signal_is_audited_409(freeze_clock, queue_recorders):
    adapter = ChainApprovalAdapter()  # NO correlated events
    seed_chain_approval(adapter)
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/approve", json={"ordered_chain": True})

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "ORDERED_CHAIN_UNAVAILABLE"
    denial = next(
        e for e in adapter.audit_entries
        if e.get("action") == approvals.ACTION_DENIED
        and (e.get("details") or {}).get("code") == "ORDERED_CHAIN_UNAVAILABLE"
    )
    assert denial is not None
    assert adapter.proposals["prop-1"]["status"] == "drafted", "nothing is written"
    assert queue_recorders["legacy"] == [] and queue_recorders["chains"] == []


def test_chain_task_containment_exploding_executor_never_raises(monkeypatch: pytest.MonkeyPatch):
    def boom(*args: Any, **kwargs: Any):
        raise RuntimeError("chain exploded")

    monkeypatch.setattr(chain_executor, "execute_chain", boom)
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: object())

    result = celery_worker.remediation_chain_apply(PROPOSAL_ID, CHAIN_ID)
    assert result == {"proposal_id": PROPOSAL_ID, "chain_id": CHAIN_ID, "status": "failed",
                      "error": "chain exploded"}

    # Blank ids / no adapter are contained skips too.
    assert celery_worker.remediation_chain_apply("", "")["status"] == "skipped"
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: None)
    assert celery_worker.remediation_chain_apply(PROPOSAL_ID, CHAIN_ID)["status"] == "skipped"


def test_chain_aware_apply_retry(freeze_clock, queue_recorders):
    adapter = ChainApprovalAdapter()
    adapter.seed_proposal(status="approved")
    # The chain-mode approval audit stamped chain_id into the decision details.
    adapter.audit_entries.append({
        "id": "audit-1",
        "user_id": OWNER["uid"],
        "action": approvals.ACTION_APPROVED,
        "resource_type": "remediation_proposal",
        "resource_id": "prop-1",
        "details": {"chain_id": "chain-xyz"},
        "created_at": WEDNESDAY_NOON,
    })
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/apply-retry")

    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {"item", "apply_queued"}
    assert body["apply_queued"] is True
    assert queue_recorders["chains"] == [("prop-1", "chain-xyz")]
    assert queue_recorders["legacy"] == [], "a chain retry must NOT drop to a single apply"


def test_legacy_apply_retry_stays_single_lane(freeze_clock, queue_recorders):
    adapter = ChainApprovalAdapter()
    adapter.seed_proposal(status="approved")  # no chain audit
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/apply-retry")

    assert response.status_code == 200
    assert queue_recorders["legacy"] == ["prop-1"]
    assert queue_recorders["chains"] == []
