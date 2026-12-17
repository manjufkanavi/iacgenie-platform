# SPDX-License-Identifier: MPL-2.0
"""F7.3 ``remediation_draft`` Celery task - containment, offline.

The worker's promise is narrow and absolute: it NEVER raises. A vanished row, a
hostile adapter, a dead model - all come back as summary dicts, because the router
already answered 201 with a proposal id and a propagated exception would surface
nowhere an operator can see it. These tests drive the task function DIRECTLY (no
broker, no ``.delay``), swapping ``_get_optional_adapter`` and the drafting agent
for doubles.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_remediation_worker.py -q
"""

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import agents.remediation_agent as agent_module  # noqa: E402
import celery_worker  # noqa: E402
from agents.remediation_agent import RemediationDraftError  # noqa: E402
from _row_shape_fakes import _Row  # noqa: E402 (tests/unit is on sys.path under pytest)

PROPOSAL_ID = "prop-worker"
PROJECT = "proj-worker"

PROPOSAL_ROW = {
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
    "context_manifest_json": None,
    "draft_error": None,
    "created_by_agent": "remediation-agent",
    "created_at": "2026-03-01T12:00:00+00:00",
    "updated_at": None,
    "approved_by": None,
    "approved_at": None,
    "window_ok": None,
}

GOOD_PROPOSAL = {
    "title": "Scope SSH ingress",
    "summary": "Narrow the CIDR block.",
    "reasoning": "Minimal converging change; no destroys.",
    "expected_outcome": "converges; no destroys",
    "unified_diff": "--- a/main.tf\n+++ b/main.tf\n",
    "diff_files": [{"path": "main.tf", "before": "a\n", "after": "b\n", "added": 1, "removed": 1}],
    "blast_radius": {"resources_changed": 1},
}


class WorkerAdapter:
    """Emulates the three statements the task issues; records everything."""

    #: Column order pinned by migration 023 - what a POSITIONAL driver would hand
    #: back for ``SELECT *``, i.e. a row with no names attached.
    COLUMN_ORDER = (
        "id",
        "project_id",
        "drift_event_id",
        "status",
        "title",
        "summary",
        "reasoning",
        "expected_outcome",
        "diff_unified",
        "diff_files_json",
        "blast_radius_json",
        "context_manifest_json",
        "draft_error",
        "created_by_agent",
        "created_at",
        "updated_at",
        "approved_by",
        "approved_at",
        "window_ok",
    )

    def __init__(
        self,
        *,
        row: Optional[Dict[str, Any]] = None,
        event_row: Optional[Dict[str, Any]] = None,
        explode_on: str = "",
        positional: bool = False,
        row_shape: bool = False,
    ) -> None:
        self.row = dict(row) if row is not None else None
        #: The drift_events row ``load_drift_event`` should find (None = vanished).
        self.event_row = dict(event_row) if event_row is not None else None
        self.explode_on = explode_on
        #: Emulate a cursor that returns tuples instead of named rows.
        self.positional = positional
        #: T14 (kanban t_c9685858): emulate sqlalchemy.engine.Row results —
        #: non-dict ``_mapping``, no callable ``keys()``, neither list nor tuple.
        self.row_shape = row_shape
        self.calls: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})
        if self.explode_on and self.explode_on in statement:
            raise RuntimeError(f"{self.explode_on} exploded")
        if statement.startswith("SELECT * FROM remediation_proposals"):
            if self.row is None:
                return []
            if self.row_shape:
                return [_Row(dict(self.row))]
            return [tuple(self.row[c] for c in self.COLUMN_ORDER)] if self.positional else [dict(self.row)]
        if statement.startswith("SELECT id, project_id, drift_event_id") and (self.positional or self.row_shape):
            if self.row is None:
                return []
            if self.row_shape:
                return [_Row({c: self.row[c] for c in self.COLUMN_ORDER})]
            return [tuple(self.row[c] for c in self.COLUMN_ORDER)]
        if statement.startswith("SELECT id, workspace_id") and "FROM drift_events" in statement:
            # B-2 (kanban t_a741618b): the shared loader's explicit 11-column read.
            if self.event_row is None:
                return []
            return [_Row(dict(self.event_row))] if self.row_shape else [dict(self.event_row)]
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


class StubAgent:
    """Stands in for the LLM-backed drafter."""

    def __init__(self, *, proposal: Optional[Dict[str, Any]] = None, error: Optional[Exception] = None):
        self.proposal = proposal
        self.error = error
        self.seen_contexts: List[Dict[str, Any]] = []

    async def draft(self, context: Dict[str, Any]) -> Dict[str, Any]:
        self.seen_contexts.append(context)
        if self.error is not None:
            raise self.error
        return dict(self.proposal or GOOD_PROPOSAL)


@pytest.fixture()
def wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Point the task at doubles and a repository that exists on disk."""

    def _wire(adapter: WorkerAdapter, agent: StubAgent) -> StubAgent:
        monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: adapter)
        monkeypatch.setattr(agent_module, "RemediationDraftingAgent", lambda *a, **k: agent)
        monkeypatch.setenv("REMEDIATION_REPO_DIR", str(tmp_path))
        (tmp_path / "main.tf").write_text('resource "null_resource" "x" {}\n', encoding="utf-8")
        return agent

    return _wire


# ---------------------------------------------------------------------------


def test_blank_proposal_id_is_skipped_without_touching_the_database(wire):
    adapter = WorkerAdapter()
    agent = wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft("   ")

    assert summary == {"proposal_id": "", "status": "skipped", "error": "missing proposal_id"}
    assert adapter.calls == []
    assert agent.seen_contexts == []


def test_missing_database_is_a_skip_not_a_crash(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: None)

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "skipped"
    assert "adapter" in summary["error"]


def test_vanished_row_short_circuits_the_draft(wire):
    adapter = WorkerAdapter(row=None)
    agent = wire(adapter, StubAgent())
    assert agent.seen_contexts == [], "no inference budget spent on a row that does not exist"

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary == {
        "proposal_id": PROPOSAL_ID,
        "status": "skipped",
        "error": "proposal row not found",
    }
    assert agent.seen_contexts == [], "no inference budget spent on a row that does not exist"


def test_successful_draft_fills_the_row_and_clears_errors(wire):
    adapter = WorkerAdapter(row=PROPOSAL_ROW)
    agent = wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert len(agent.seen_contexts) == 1, "exactly one drafting run per proposal"

    assert summary["proposal_id"] == PROPOSAL_ID
    assert summary["status"] == "drafted"
    assert summary["files"] == 1
    assert summary["context_sections_total"] == 8

    row = adapter.row
    assert row["title"] == "Scope SSH ingress"
    assert row["summary"] == "Narrow the CIDR block."
    assert '"main.tf"' in row["diff_files_json"]
    assert row["draft_error"] is None
    assert row["updated_at"] is not None
    manifest = row["context_manifest_json"]
    assert "repo_head" in manifest and "policy_pack" in manifest


def test_draft_failure_is_written_to_draft_error_and_status_stays_drafted(wire):
    adapter = WorkerAdapter(row=PROPOSAL_ROW)
    wire(adapter, StubAgent(error=RemediationDraftError("invalid_proposal", "hallucinated path")))

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "failed"
    assert "hallucinated path" in summary["error"]
    assert adapter.row["draft_error"] and "hallucinated path" in adapter.row["draft_error"]
    assert adapter.row["title"] is None, "a failed draft must not look finished"


def test_positional_driver_rows_are_still_readable(wire):
    """A cursor that returns tuples must not silently skip every draft."""
    adapter = WorkerAdapter(row=PROPOSAL_ROW, positional=True)
    agent = wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted", summary
    assert adapter.row["title"] == "Scope SSH ingress"
    assert len(agent.seen_contexts) == 1


def test_an_unnamable_row_is_skipped_rather_than_guessed(wire):
    """Guessing a column order would write values into the WRONG columns."""

    class AnonymousAdapter(WorkerAdapter):
        async def _junk(self, sql: str, params: Optional[Dict[str, Any]] = None):
            self.calls.append({"sql": " ".join(sql.split()), "params": dict(params or {})})
            # Neither statement can be rescued: a two-cell tuple has no names and
            # no correspondence to any column list.
            return [("???", "garbage")]

        async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
            return await self._junk(sql, params)

        async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
            return await self._junk(sql, params)

    adapter = AnonymousAdapter(row=PROPOSAL_ROW)
    agent = wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "skipped"
    assert agent.seen_contexts == []


def test_the_task_swallows_a_hostile_adapter(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: WorkerAdapter(explode_on="SELECT"))

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["proposal_id"] == PROPOSAL_ID
    assert summary["status"] == "failed"
    assert "exploded" in summary["error"]


#: A realistic drift_events row (migration 034 shape, explicit-column subset).
DRIFT_EVENT_ROW = {
    "id": "evt-42",
    "workspace_id": "ws-42",
    "project_id": PROJECT,
    "source": "tofu-refresh",
    "scan_id": "scan-9",
    "resource_address": "aws_security_group.web",
    "action": "update",
    "attribute_diff": '{"ingress": ["0.0.0.0/0"]}',
    "severity": "high",
    "status": "open",
    "detected_at": "2026-03-01T11:00:00+00:00",
}


def test_draft_loads_the_real_drift_event(wire):
    """B-2: the drafter now sees resource_address/action/severity/attribute_diff."""
    row = dict(PROPOSAL_ROW, drift_event_id="evt-42")
    adapter = WorkerAdapter(row=row, event_row=DRIFT_EVENT_ROW)
    agent = wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted"
    context = agent.seen_contexts[0]
    assert context["project_id"] == PROJECT
    trigger = context["trigger"]["event"]
    assert trigger["resource_address"] == "aws_security_group.web"
    assert trigger["action"] == "update"
    assert trigger["severity"] == "high"
    assert trigger["attribute_diff"] == '{"ingress": ["0.0.0.0/0"]}'
    assert trigger["workspace_id"] == "ws-42"
    # Lineage stays attached so the proposal card can trace both directions.
    assert trigger["proposal_id"] == PROPOSAL_ID
    assert trigger["linked_from"] == "remediation_proposals"
    # The real row names itself via its own ``id`` column (migration 034 shape).
    assert trigger["id"] == "evt-42"


def test_vanished_drift_event_degrades_to_the_labelled_stub(wire, caplog):
    """The event row went away: draft STILL succeeds, and says why."""
    import logging

    row = dict(PROPOSAL_ROW, drift_event_id="evt-gone")
    adapter = WorkerAdapter(row=row)  # no event_row -> loader returns None
    agent = wire(adapter, StubAgent())

    with caplog.at_level(logging.WARNING):
        summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted"
    assert adapter.row["draft_error"] is None, "a vanished event must not fail the draft"
    trigger = agent.seen_contexts[0]["trigger"]["event"]
    assert "not found" in trigger["note"]
    assert "resource_address" not in trigger
    assert any("evt-gone" in record.getMessage() for record in caplog.records), (
        "the fallback must be visible in the logs"
    )


def test_null_drift_event_id_keeps_the_soft_stub_path(wire):
    """A manually commissioned proposal (no event) is untouched by the lookup."""
    row = dict(PROPOSAL_ROW, drift_event_id=None)
    adapter = WorkerAdapter(row=row, event_row=DRIFT_EVENT_ROW)
    agent = wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted"
    trigger = agent.seen_contexts[0]["trigger"]["event"]
    assert trigger["proposal_id"] == PROPOSAL_ID
    assert "resource_address" not in trigger, "no event id => no event lookup, ever"
    assert not any("drift_events" in sql for sql in adapter.statements())


# ---------------------------------------------------------------------------
# T14 (kanban t_c9685858): Row-shape red/green — sqlalchemy hands back Rows
# ---------------------------------------------------------------------------


def test_row_shape_drafter_finds_and_fills_proposal(wire):
    """A live-driver Row must be FOUND and mapped, not 'arrived unnamed'/skipped."""
    adapter = WorkerAdapter(row=PROPOSAL_ROW, row_shape=True)
    agent = wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted", summary
    assert len(agent.seen_contexts) == 1, "the drafter must run exactly once on the found row"
    assert adapter.row["title"] == "Scope SSH ingress"
    assert adapter.row["draft_error"] is None


def test_row_shape_drafter_reads_real_drift_event(wire):
    """Row-shaped drift_events rows must yield real trigger fields (site #3 lane)."""
    row = dict(PROPOSAL_ROW, drift_event_id="evt-42")
    adapter = WorkerAdapter(row=row, event_row=DRIFT_EVENT_ROW, row_shape=True)
    agent = wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted", summary
    trigger = agent.seen_contexts[0]["trigger"]["event"]
    assert trigger["resource_address"] == "aws_security_group.web"
    assert trigger["action"] == "update"
    assert trigger["severity"] == "high"
    assert trigger["attribute_diff"] == '{"ingress": ["0.0.0.0/0"]}'



# ---------------------------------------------------------------------------
# T16 (kanban t_d5116232): thread workspace_id into context assembly
# ---------------------------------------------------------------------------


def _spy_assemble_context(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Record every ``assemble_context`` call, then delegate to the REAL one.

    WHY patch the module attribute: ``_remediation_draft`` imports
    ``assemble_context`` function-locally, so ``services.remediation.context_assembler``
    is the only interception point (an attribute on ``celery_worker`` does not
    exist until call time). Delegation keeps the existing draft assertions intact.
    """
    from services.remediation import context_assembler as assembler_module

    real = assembler_module.assemble_context
    calls: List[Dict[str, Any]] = []

    async def spy(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(assembler_module, "assemble_context", spy)
    return calls


def test_draft_threads_workspace_id_from_the_drift_event(wire, monkeypatch: pytest.MonkeyPatch):
    """The loaded drift event's workspace_id must reach the assembler verbatim."""
    calls = _spy_assemble_context(monkeypatch)
    row = dict(PROPOSAL_ROW, drift_event_id="evt-42")
    adapter = WorkerAdapter(row=row, event_row=DRIFT_EVENT_ROW)
    wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted", summary
    assert len(calls) == 1
    assert "workspace_id" in calls[0], "the worker must opt in explicitly"
    assert calls[0]["workspace_id"] == "ws-42"


def test_vanished_event_threads_no_workspace_id(wire, monkeypatch: pytest.MonkeyPatch):
    """A vanished event row degrades to the stub; NEVER invent a workspace id."""
    calls = _spy_assemble_context(monkeypatch)
    row = dict(PROPOSAL_ROW, drift_event_id="evt-gone")
    adapter = WorkerAdapter(row=row)  # no event_row -> loader returns None
    wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted", summary
    assert len(calls) == 1
    assert "workspace_id" in calls[0]
    assert calls[0]["workspace_id"] is None


def test_null_drift_event_id_threads_no_workspace_id(wire, monkeypatch: pytest.MonkeyPatch):
    """A manual proposal (no event) keeps the soft-stub path untouched."""
    calls = _spy_assemble_context(monkeypatch)
    row = dict(PROPOSAL_ROW, drift_event_id=None)
    adapter = WorkerAdapter(row=row, event_row=DRIFT_EVENT_ROW)
    wire(adapter, StubAgent())

    summary = celery_worker.remediation_draft(PROPOSAL_ID)

    assert summary["status"] == "drafted", summary
    assert len(calls) == 1
    assert "workspace_id" in calls[0]
    assert calls[0]["workspace_id"] is None
    assert not any("drift_events" in sql for sql in adapter.statements())
