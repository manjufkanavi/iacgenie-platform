# SPDX-License-Identifier: MPL-2.0
"""B-1 ``apply_executor`` tests - the ten-step apply policy, offline (kanban t_a741618b).

Doubling strategy cloned from ``tests/unit/test_remediation_worker.py``: a
SQL-emulating adapter double, a fake tofu runner injected through the ``runner=``
seam, and a tmp_path WORKSPACE_ROOT with a real sandbox directory. The pre-apply
capture runs REAL (``rollback_artifacts.capture_snapshot`` writes fs-mode triads
under ``_rollbacks/`` when MinIO mode is off), so the happy path proves the
safety net actually lands on disk; the ledger rows themselves are answered by
the adapter double.

Every post-gate fault must be FAIL-CLOSED: status stays ``approved``, an
``apply_failed`` audit entry exists and the runner was NEVER called. The module
never raises - an exploding adapter comes back as a summary dict.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_remediation_apply.py -q
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
from services.remediation.apply_executor import (  # noqa: E402
    ACTION_APPLIED,
    ACTION_APPLY_FAILED,
    ACTION_ROLLED_BACK,
    execute_proposal_apply,
    rollback_proposal,
)

PROPOSAL_ID = "p1"
PROJECT = "proj-1"
WORKSPACE = "ws-1"


def make_proposal(**overrides: Any) -> Dict[str, Any]:
    row = {
        "id": PROPOSAL_ID,
        "project_id": PROJECT,
        "drift_event_id": "evt-1",
        "status": "approved",
        "title": "Converge SG ingress",
        "diff_files_json": json.dumps(
            [{"path": "main.tf", "before": "old\n", "after": "new\n"}]
        ),
        "approved_by": "uid-approver",
        "approved_at": None,
        "updated_at": None,
    }
    row.update(overrides)
    return row


DRIFT_EVENT = {
    "id": "evt-1",
    "workspace_id": WORKSPACE,
    "project_id": PROJECT,
    "source": "tofu-refresh",
    "scan_id": "scan-1",
    "resource_address": "aws_security_group.web",
    "action": "update",
    "attribute_diff": "{}",
    "severity": "high",
    "status": "open",
    "detected_at": None,
}


class ApplyAdapter:
    """Emulates every statement the executor issues; records all of them."""

    def __init__(
        self,
        *,
        proposal: Optional[Dict[str, Any]] = None,
        event: Optional[Dict[str, Any]] = DRIFT_EVENT,
        ledger_fault: bool = False,
        audit_raises: bool = False,
        guard_misses: bool = False,
        explode: bool = False,
    ) -> None:
        self.proposal = dict(proposal) if proposal is not None else None
        self.event = dict(event) if event is not None else None
        self.ledger_fault = ledger_fault
        self.audit_raises = audit_raises
        #: Emulate the race where the guarded UPDATE hits zero rows.
        self.guard_misses = guard_misses
        self.explode = explode
        self.audit_entries: List[Dict[str, Any]] = []
        self.ledger_rows: List[Dict[str, Any]] = []
        self.statements: List[str] = []

    async def create_audit_log(self, user_id: str, log: Dict[str, Any]) -> str:
        if self.audit_raises:
            raise RuntimeError("audit sink exploded")
        self.audit_entries.append({"user_id": user_id, **log})
        return f"audit-{len(self.audit_entries)}"

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        if self.explode:
            raise RuntimeError("adapter exploded")
        if statement.startswith("SELECT id, project_id, drift_event_id"):
            return [] if self.proposal is None else [dict(self.proposal)]
        if statement.startswith("SELECT id, workspace_id") and "FROM drift_events" in statement:
            return [] if self.event is None else [dict(self.event)]
        if statement.startswith("UPDATE remediation_proposals SET status = 'applied'"):
            # Guarded transition: emulate the WHERE status='approved' precondition.
            if (
                self.proposal is not None
                and not self.guard_misses
                and self.proposal.get("status") == "approved"
            ):
                self.proposal["status"] = "applied"
            return []
        if statement.startswith("UPDATE remediation_proposals SET status = 'rolled_back'"):
            if self.proposal is not None and self.proposal.get("status") == "applied":
                self.proposal["status"] = "rolled_back"
            return []
        # rollback_artifacts ledger (placeholders arrive SQLAlchemy-rewritten).
        if "COALESCE(MAX(artifact_seq)" in statement:
            return [{"next_seq": len(self.ledger_rows) + 1}]
        if statement.startswith("INSERT INTO rollback_artifacts"):
            if self.ledger_fault:
                raise RuntimeError('relation "rollback_artifacts" does not exist')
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
    """A real workspace root holding one plausible tofu sandbox."""
    ws = tmp_path / WORKSPACE
    ws.mkdir()
    (ws / "main.tf").write_text("old\n", encoding="utf-8")
    (ws / "terraform.tfstate").write_text('{"version": 4}\n', encoding="utf-8")
    return tmp_path


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_happy_path_captures_writes_applies_and_flips_status(sandbox: Path):
    adapter = ApplyAdapter(proposal=make_proposal())
    runner = FakeRunner()

    summary = run(
        execute_proposal_apply(adapter, PROPOSAL_ID, runner=runner, workspace_root=str(sandbox))
    )

    assert summary["status"] == "applied"
    assert summary["files_written"] == 1
    assert summary["artifact_id"], "a pre_apply triad must have been captured"
    assert summary["status_confirmed"] is True
    assert summary["audit_ok"] is True

    # The diff physically landed BEFORE the apply ran.
    assert (sandbox / WORKSPACE / "main.tf").read_text(encoding="utf-8") == "new\n"
    assert runner.calls == [(WORKSPACE, "apply")]

    # Guarded status flip + applied audit entry + ledger row on disk.
    assert adapter.proposal["status"] == "applied"
    assert ACTION_APPLIED in adapter.actions()
    assert len(adapter.ledger_rows) == 1
    assert adapter.ledger_rows[0]["purpose"] == "pre_apply"
    # fs-mode triads land under <workspace_root>/_rollbacks/<project>/<folder>.
    rollbacks = list((sandbox / "_rollbacks").rglob("manifest.json"))
    assert rollbacks, "fs-mode triad under _rollbacks/"


# ---------------------------------------------------------------------------
# Skips (nothing to do, nothing audited)
# ---------------------------------------------------------------------------


def test_blank_proposal_id_is_skipped_without_touching_the_database():
    adapter = ApplyAdapter(proposal=make_proposal())
    summary = run(execute_proposal_apply(adapter, "   ", workspace_root="/nonexistent"))
    assert summary == {"proposal_id": "", "status": "skipped", "error": "missing proposal_id"}
    assert adapter.statements == []


def test_task_skips_without_a_database(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: None)
    summary = celery_worker.remediation_apply(PROPOSAL_ID)
    assert summary["status"] == "skipped"
    assert "adapter" in summary["error"]


def test_task_skips_a_blank_id():
    summary = celery_worker.remediation_apply("  ")
    assert summary == {"proposal_id": "", "status": "skipped", "error": "missing proposal_id"}


def test_missing_proposal_row_is_a_skip(sandbox: Path):
    adapter = ApplyAdapter(proposal=None)
    summary = run(
        execute_proposal_apply(adapter, PROPOSAL_ID, runner=FakeRunner(), workspace_root=str(sandbox))
    )
    assert summary["status"] == "skipped"
    assert summary["error"] == "proposal row not found"


def test_unapproved_status_never_applies(sandbox: Path):
    for status in ("drafted", "gated", "rejected", "applied", "rolled_back"):
        adapter = ApplyAdapter(proposal=make_proposal(status=status))
        runner = FakeRunner()
        summary = run(
            execute_proposal_apply(adapter, PROPOSAL_ID, runner=runner, workspace_root=str(sandbox))
        )
        assert summary["status"] == "skipped", status
        assert "not approved" in summary["error"]
        assert runner.calls == [], f"status={status} must never reach tofu"
        assert adapter.audit_entries == [], "skips are not failures; no audit noise"


# ---------------------------------------------------------------------------
# Fail-closed refusals: status stays approved, apply_failed audited, runner untouched
# ---------------------------------------------------------------------------


def _refusal_case(adapter_kwargs: Dict[str, Any], sandbox: Path, expect: str):
    adapter = ApplyAdapter(proposal=make_proposal(**adapter_kwargs.get("proposal_overrides", {})), **{
        k: v for k, v in adapter_kwargs.items() if k != "proposal_overrides"
    })
    runner = FakeRunner()
    summary = run(
        execute_proposal_apply(adapter, PROPOSAL_ID, runner=runner, workspace_root=str(sandbox))
    )
    assert summary["status"] == "failed"
    assert expect in summary["error"]
    assert adapter.proposal["status"] == "approved", "fail-closed: the row stays approved"
    assert ACTION_APPLY_FAILED in adapter.actions()
    assert runner.calls == [], "a refused proposal must NEVER reach tofu"
    return summary


def test_missing_drift_event_id_refuses(sandbox: Path):
    _refusal_case({"proposal_overrides": {"drift_event_id": None}}, sandbox, "drift_event_id")


def test_vanished_drift_event_refuses(sandbox: Path):
    _refusal_case({"event": None}, sandbox, "not found")


def test_unsafe_workspace_id_refuses(tmp_path: Path):
    event = dict(DRIFT_EVENT, workspace_id="../evil")
    _refusal_case({"event": event}, tmp_path, "unsafe")


def test_missing_sandbox_directory_refuses(tmp_path: Path):
    _refusal_case({}, tmp_path, "not a directory")


def test_empty_diff_files_refuse(sandbox: Path):
    _refusal_case({"proposal_overrides": {"diff_files_json": "[]"}}, sandbox, "no file-level diff")


def test_unparsable_diff_files_refuse(sandbox: Path):
    _refusal_case({"proposal_overrides": {"diff_files_json": "{not json"}}, sandbox, "no file-level diff")


def test_unified_diff_only_proposal_refuses(sandbox: Path):
    """No patch applier exists: refuse rather than guess (Risks #2)."""
    payload = json.dumps([{"unified_diff": "--- a/main.tf\n+++ b/main.tf\n"}])
    _refusal_case({"proposal_overrides": {"diff_files_json": payload}}, sandbox, "no file-level diff")


def test_capture_fault_aborts_before_any_write(sandbox: Path):
    summary = _refusal_case({"ledger_fault": True}, sandbox, "capture")
    assert "REFUSED" in summary["error"]
    assert (sandbox / WORKSPACE / "main.tf").read_text(encoding="utf-8") == "old\n", (
        "no byte may change when the safety net could not be captured"
    )


# ---------------------------------------------------------------------------
# Diff verification
# ---------------------------------------------------------------------------


def test_before_mismatch_aborts_with_no_write_and_no_apply(sandbox: Path):
    payload = json.dumps([{"path": "main.tf", "before": "stale\n", "after": "new\n"}])
    summary = _refusal_case({"proposal_overrides": {"diff_files_json": payload}}, sandbox, "before")
    assert (sandbox / WORKSPACE / "main.tf").read_text(encoding="utf-8") == "old\n"
    assert "artifact_id" not in summary or summary.get("artifact_id") is not None


def test_traversal_path_is_rejected(sandbox: Path):
    payload = json.dumps([{"path": "../evil.tf", "before": "", "after": "pwned\n"}])
    _refusal_case({"proposal_overrides": {"diff_files_json": payload}}, sandbox, "unsafe")
    assert not (sandbox.parent / "evil.tf").exists()
    assert not (sandbox / "evil.tf").exists()


def test_absent_file_with_nonempty_before_refuses(sandbox: Path):
    payload = json.dumps([{"path": "ghost.tf", "before": "expected\n", "after": "x\n"}])
    _refusal_case({"proposal_overrides": {"diff_files_json": payload}}, sandbox, "absent")


def test_new_file_with_empty_before_is_written(sandbox: Path):
    """before == '' means 'the file does not exist yet' - creation is legal."""
    adapter = ApplyAdapter(
        proposal=make_proposal(diff_files_json=json.dumps(
            [{"path": "extra.tf", "before": "", "after": "new resource\n"}]
        ))
    )
    runner = FakeRunner()
    summary = run(
        execute_proposal_apply(adapter, PROPOSAL_ID, runner=runner, workspace_root=str(sandbox))
    )
    assert summary["status"] == "applied"
    assert (sandbox / WORKSPACE / "extra.tf").read_text(encoding="utf-8") == "new resource\n"


# ---------------------------------------------------------------------------
# Runner failure and races
# ---------------------------------------------------------------------------


def test_runner_failure_keeps_status_approved_and_never_restores(sandbox: Path):
    adapter = ApplyAdapter(proposal=make_proposal())
    runner = FakeRunner(ok=False)

    summary = run(
        execute_proposal_apply(adapter, PROPOSAL_ID, runner=runner, workspace_root=str(sandbox))
    )

    assert summary["status"] == "failed"
    assert "failed to apply" in summary["error"]
    assert adapter.proposal["status"] == "approved", "re-enqueue must stay possible"
    assert ACTION_APPLY_FAILED in adapter.actions()
    assert runner.calls == [(WORKSPACE, "apply")]
    assert not any("rolled_back_at" in sql for sql in adapter.statements), (
        "no automatic restore: the pre_apply triad is the operator's undo (Risks #4)"
    )
    assert summary.get("artifact_id"), "the captured triad is disclosed for the undo"


def test_guarded_update_race_is_disclosed_not_overwritten(sandbox: Path):
    adapter = ApplyAdapter(proposal=make_proposal(), guard_misses=True)
    runner = FakeRunner()

    summary = run(
        execute_proposal_apply(adapter, PROPOSAL_ID, runner=runner, workspace_root=str(sandbox))
    )

    assert summary["status"] == "applied"
    assert summary["status_confirmed"] is False, "the miss must be DISCLOSED"
    assert adapter.proposal["status"] == "approved", "never overwrite a row that moved under us"


def test_audit_failure_still_flips_status_and_discloses(sandbox: Path):
    """Risks #5: the physical world changed; leaving 'approved' invites a double-apply."""
    adapter = ApplyAdapter(proposal=make_proposal(), audit_raises=True)
    runner = FakeRunner()

    summary = run(
        execute_proposal_apply(adapter, PROPOSAL_ID, runner=runner, workspace_root=str(sandbox))
    )

    assert summary["status"] == "applied"
    assert summary["audit_failed"] is True
    assert adapter.proposal["status"] == "applied"


def test_exploding_adapter_returns_a_summary_and_never_raises(sandbox: Path):
    adapter = ApplyAdapter(proposal=make_proposal(), explode=True)
    summary = run(
        execute_proposal_apply(adapter, PROPOSAL_ID, runner=FakeRunner(), workspace_root=str(sandbox))
    )
    assert isinstance(summary, dict)
    assert summary["proposal_id"] == PROPOSAL_ID
    assert summary["status"] in ("failed", "skipped")


# ---------------------------------------------------------------------------
# Rollback core
# ---------------------------------------------------------------------------


@pytest.fixture()
def stub_restore(monkeypatch: pytest.MonkeyPatch):
    """Neutralise the artifact machinery; record every call."""
    from services import rollback_artifacts as ra

    calls: Dict[str, Any] = {"list": [], "captures": [], "state": [], "code": [], "marked": []}
    artifact = {
        "id": "art-1",
        "purpose": "pre_apply",
        "state_present": True,
        "rolled_back_at": None,
        "session_id": WORKSPACE,
        "state_sha256": "deadbeef",
    }

    async def fake_list(**kwargs: Any):
        calls["list"].append(kwargs)
        return [dict(artifact)]

    async def fake_capture(**kwargs: Any):
        calls["captures"].append(kwargs)
        return {"artifact_id": "safety-1"}

    async def fake_restore_state(row: Dict[str, Any], *, workspace_root: str):
        calls["state"].append(row)
        return {"restored": True, "verified": True}

    async def fake_restore_code(row: Dict[str, Any], *, workspace_root: str):
        calls["code"].append(row)
        return {"restored": ["main.tf"], "skipped": [], "wiped": 0}

    async def fake_mark(artifact_id: str, *, actor_uid: Any, adapter: Any = None):
        calls["marked"].append(artifact_id)
        return True

    monkeypatch.setattr(ra, "list_artifacts", fake_list)
    monkeypatch.setattr(ra, "capture_snapshot", fake_capture)
    monkeypatch.setattr(ra, "restore_state", fake_restore_state)
    monkeypatch.setattr(ra, "restore_code", fake_restore_code)
    monkeypatch.setattr(ra, "mark_rolled_back", fake_mark)
    return calls


def test_rollback_restores_flips_and_audits(sandbox: Path, stub_restore: Dict[str, Any]):
    adapter = ApplyAdapter(proposal=make_proposal(status="applied"))

    summary = run(
        rollback_proposal(adapter, PROPOSAL_ID, actor_uid="uid-owner", workspace_root=str(sandbox))
    )

    assert summary["status"] == "rolled_back"
    assert summary["artifact_id"] == "art-1"
    assert summary["safety_backup_id"] == "safety-1"
    assert summary["partial"] is False
    assert summary["status_confirmed"] is True
    assert adapter.proposal["status"] == "rolled_back"
    assert ACTION_ROLLED_BACK in adapter.actions()
    # The safety backup is captured BEFORE anything is restored, and it names
    # the triad it protects against.
    assert stub_restore["captures"][0]["purpose"] == "pre_restore"
    assert stub_restore["captures"][0]["restored_from_id"] == "art-1"
    assert stub_restore["marked"] == ["art-1"]


def test_rollback_missing_proposal_is_not_found():
    adapter = ApplyAdapter(proposal=None)
    summary = run(rollback_proposal(adapter, PROPOSAL_ID, actor_uid="u"))
    assert summary["status"] == "not_found"


def test_rollback_wrong_status_is_refused_structured(sandbox: Path):
    adapter = ApplyAdapter(proposal=make_proposal(status="approved"))
    summary = run(rollback_proposal(adapter, PROPOSAL_ID, actor_uid="u", workspace_root=str(sandbox)))
    assert summary["status"] == "wrong_status"
    assert summary["current_status"] == "approved"


def test_rollback_without_artifact_is_a_named_failure(sandbox: Path, monkeypatch: pytest.MonkeyPatch):
    from services import rollback_artifacts as ra

    async def empty_list(**kwargs: Any):
        return []

    monkeypatch.setattr(ra, "list_artifacts", empty_list)
    adapter = ApplyAdapter(proposal=make_proposal(status="applied"))
    summary = run(rollback_proposal(adapter, PROPOSAL_ID, actor_uid="u", workspace_root=str(sandbox)))
    assert summary["status"] == "failed"
    assert summary["fault"] == "no_artifact"
    assert adapter.proposal["status"] == "applied", "a refused rollback changes NOTHING"


def test_row_map_reads_sqlalchemy_row_shape():
    """T14 (kanban t_c9685858): live-driver Rows must yield VALUES, not blanks."""
    from services.remediation.apply_executor import _row_map

    from _row_shape_fakes import _Row

    record = _row_map(_Row({"id": "prop-1", "status": "approved"}), ("id", "status"))
    assert record == {"id": "prop-1", "status": "approved"}
