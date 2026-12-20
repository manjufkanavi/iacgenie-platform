# SPDX-License-Identifier: MPL-2.0
"""P2a ``remediation_draft`` task - security-fixes branch, containment offline.

The wiring promise: a row whose intake manifest carries ``kind ==
'security_fixes'`` (or whose ``created_by_agent`` says ``security-fix-agent``)
routes to :class:`SecurityFixDraftingAgent` and NEVER touches the drift-event /
context-assembly path. Failures (including ``suppression_violation``) are stamped
into ``draft_error`` while ``status`` stays ``'drafted'``; successes fill the row
with a compact lineage manifest.

Doubling strategy cloned from ``tests/unit/test_remediation_worker.py``: the task
function is driven DIRECTLY (no broker), swapping ``_get_optional_adapter`` and
the drafter for doubles.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_security_fix_worker.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import agents.security_fix_agent as security_agent_module  # noqa: E402
import celery_worker  # noqa: E402
from agents.remediation_agent import RemediationDraftError  # noqa: E402

PROPOSAL_ID = "prop-sec-worker"
PROJECT = "proj-sec-worker"

FINDING = {
    "scanner": "trivy",
    "check_id": "AWS-0026",
    "severity": "HIGH",
    "file": "main.tf",
    "line": 12,
    "message": "S3 bucket does not have public access block",
}
INTAKE_MANIFEST = {
    "kind": "security_fixes",
    "source_session_id": "sess-abc",
    "findings": [FINDING],
    "files": [{"path": "main.tf", "content": 'resource "aws_s3_bucket" "b" {}\n'}],
}

SEC_ROW = {
    "id": PROPOSAL_ID,
    "project_id": PROJECT,
    "drift_event_id": None,
    "status": "drafted",
    "title": None,
    "summary": None,
    "reasoning": None,
    "expected_outcome": None,
    "diff_unified": None,
    "diff_files_json": None,
    "blast_radius_json": None,
    "context_manifest_json": json.dumps(INTAKE_MANIFEST),
    "draft_error": None,
    "created_by_agent": "security-fix-agent",
    "created_at": "2026-03-01T12:00:00+00:00",
    "updated_at": None,
    "approved_by": None,
    "approved_at": None,
    "window_ok": None,
}

GOOD_PROPOSAL = {
    "title": "Block public access on the S3 bucket",
    "summary": "Remove the public ACL and add an access-block resource.",
    "reasoning": "Minimal converging change; no destroys.",
    "expected_outcome": "Bucket is private; no destroys",
    "unified_diff": "--- a/main.tf\n+++ b/main.tf\n",
    "diff_files": [{"path": "main.tf", "before": "a\n", "after": "b\n", "added": 1, "removed": 1}],
    "blast_radius": {"resources_changed": 1},
}


class WorkerAdapter:
    """Emulates the statements the security-fix branch issues; records everything.

    Deliberately narrow: any drift-path SQL (drift_events load, context reads)
    raises here, which is how the routing tests prove the drift path was NOT
    taken without poking at internals.
    """

    def __init__(self, *, row: Optional[Dict[str, Any]] = None) -> None:
        self.row = dict(row) if row is not None else None
        self.calls: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})
        if statement.startswith("SELECT * FROM remediation_proposals"):
            return [] if self.row is None else [dict(self.row)]
        if statement.startswith("UPDATE remediation_proposals SET draft_error"):
            if self.row is not None:
                self.row["draft_error"] = params["draft_error"]
            return []
        if statement.startswith("UPDATE remediation_proposals SET title"):
            if self.row is not None:
                self.row.update(
                    {
                        "title": params["title"],
                        "summary": params["summary"],
                        "reasoning": params["reasoning"],
                        "expected_outcome": params["expected_outcome"],
                        "diff_unified": params["diff_unified"],
                        "diff_files_json": params["diff_files_json"],
                        "blast_radius_json": params["blast_radius_json"],
                        "context_manifest_json": params["context_manifest_json"],
                        "draft_error": None,
                        "updated_at": params["updated_at"],
                    }
                )
            return []
        raise AssertionError(f"unexpected SQL: {statement}")

    def statements(self) -> List[str]:
        return [call["sql"] for call in self.calls]


class StubSecurityAgent:
    """Stands in for SecurityFixDraftingAgent."""

    def __init__(self, *, proposal: Optional[Dict[str, Any]] = None, error: Optional[Exception] = None):
        self.proposal = proposal
        self.error = error
        self.seen_requests: List[Dict[str, Any]] = []

    async def draft(self, request: Dict[str, Any]) -> Dict[str, Any]:
        self.seen_requests.append(request)
        if self.error is not None:
            raise self.error
        return dict(self.proposal or GOOD_PROPOSAL)


@pytest.fixture()
def wire(monkeypatch: pytest.MonkeyPatch):
    """Point the task's security branch at a stub drafter."""

    def _wire(adapter: WorkerAdapter, agent: StubSecurityAgent) -> StubSecurityAgent:
        monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: adapter)
        monkeypatch.setattr(
            security_agent_module, "SecurityFixDraftingAgent", lambda *a, **k: agent
        )
        return agent

    return _wire


# ---------------------------------------------------------------------------


def test_security_fix_row_routes_to_security_agent(wire):
    adapter = WorkerAdapter(row=dict(SEC_ROW))
    agent = wire(adapter, StubSecurityAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert len(agent.seen_requests) == 1, "exactly one drafting run per proposal"
    request = agent.seen_requests[0]
    assert request["findings"] == [FINDING], "intake findings rebuilt verbatim"
    assert request["files"] == INTAKE_MANIFEST["files"]
    assert request["source_session_id"] == "sess-abc"

    assert summary["proposal_id"] == PROPOSAL_ID
    assert summary["status"] == "drafted"
    assert not [s for s in adapter.statements() if "drift_events" in s], (
        "the drift-event path must NOT be taken for a security-fix row"
    )


def test_suppression_failure_stamped_in_draft_error(wire):
    adapter = WorkerAdapter(row=dict(SEC_ROW))
    wire(
        adapter,
        StubSecurityAgent(
            error=RemediationDraftError(
                "suppression_violation", "diff_files[0].path '.trivyignore' ..."
            )
        ),
    )

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "failed"
    assert "suppression_violation" in summary["error"]
    assert adapter.row["draft_error"] and "suppression_violation" in adapter.row["draft_error"]
    assert adapter.row["status"] == "drafted", "a refused draft stays visibly unfinished"
    assert adapter.row["title"] is None, "a failed draft must not look finished"
    # The intake manifest survives, so re-running the task is safe.
    assert json.loads(adapter.row["context_manifest_json"])["kind"] == "security_fixes"


def test_success_fills_row_with_lineage_manifest(wire):
    adapter = WorkerAdapter(row=dict(SEC_ROW))
    wire(adapter, StubSecurityAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted"
    row = adapter.row
    assert row["title"] == "Block public access on the S3 bucket"
    assert '"main.tf"' in row["diff_files_json"]
    assert row["draft_error"] is None
    assert row["updated_at"] is not None
    manifest = json.loads(row["context_manifest_json"])
    assert manifest == {
        "kind": "security_fixes",
        "findings_count": 1,
        "files_count": 1,
        "source_session_id": "sess-abc",
    }, "compact lineage manifest replaces the intake payload"


def test_corrupt_manifest_records_failure(wire):
    row = dict(SEC_ROW)
    row["context_manifest_json"] = "{not valid json"
    adapter = WorkerAdapter(row=row)
    agent = wire(adapter, StubSecurityAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "failed"
    assert agent.seen_requests == [], "no inference budget spent on a corrupt intake"
    assert adapter.row["draft_error"] and "corrupt" in adapter.row["draft_error"]
    assert adapter.row["status"] == "drafted"


def test_agent_discriminator_alone_routes_to_security_branch(monkeypatch: pytest.MonkeyPatch):
    """Fallback signal: manifest absent/corrupt but created_by_agent identifies the row."""
    row = dict(SEC_ROW)
    row["context_manifest_json"] = None
    adapter = WorkerAdapter(row=row)
    agent = StubSecurityAgent(error=RemediationDraftError("bad_context", "no findings"))
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: adapter)
    monkeypatch.setattr(
        security_agent_module, "SecurityFixDraftingAgent", lambda *a, **k: agent
    )

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "failed"
    assert "corrupt" in adapter.row["draft_error"]
    assert not [s for s in adapter.statements() if "drift_events" in s]
