# SPDX-License-Identifier: MPL-2.0
"""Card P2.1 item 8: LangGraph CM leg nodes (configuring/verifying).

Offline by design, mirroring tests/test_orchestrator_verify_loop.py: every
external collaborator is doubled and the workspace root is redirected into
tmp_path. ``agents.cm_stage_agent.run_cm_stage`` is faked (NO docker), so the
assertions are about ROUTING, ORDERING, SILENT SKIP-ROUTING and escalation
honesty \u2014 not about the CM substrate itself.

Covered:
  * composite -> converge then verify execute in order (spec-derived tool),
    with APPLYING -> CONFIGURING -> VERIFYING -> TESTING phase broadcasts;
  * flat/no-election -> SILENT skip: no configure/verify stage broadcasts, no
    status mutation, applying -> testing direct (legacy zero-diff);
  * leg failure -> human_review escalation naming BOTH live layers;
  * _default_route / _wire_conditional_edges parity (edge set + router logic).
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))

from services.tofu_runner import StageResult  # noqa: E402
from modules.workflow_engine import orchestrator as orch_mod  # noqa: E402
from modules.workflow_engine.orchestrator import (  # noqa: E402
    WorkflowOrchestrator,
    _route_after_applying,
)
from modules.workflow_engine.event_broadcast import (  # noqa: E402
    EventBroadcastService,
    EventType,
)
from modules.workflow_engine.state_machine import SessionState  # noqa: E402


COMPOSITE_SPEC = {
    "resources": [{"type": "aws_instance", "name": "web"}],
    "components": [
        {"id": "infra", "tool": "opentofu", "resources": ["web"]},
        {"id": "webcfg", "tool": "ansible"},
    ],
}


class FakeRedis:
    def __init__(self):
        self.published = []

    def is_connected(self):
        return True

    def publish(self, channel, payload):
        self.published.append((channel, payload))
        return 1


def ok_result(stage, attempt=1):
    return StageResult(stage=stage, attempt=attempt, exit_code=0, ok=True,
                       stdout_tail="", stderr_tail="", duration_ms=7,
                       diagnostics=[], artifacts={}, log_ref=None)


class ScriptedRunner:
    def __init__(self):
        self.calls = []

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append((session_id, command, attempt))
        return ok_result(command, attempt)

    def commands(self):
        return [cmd for _, cmd, _ in self.calls]


class RecordingCMRunner:
    """Doubles agents.cm_stage_agent.run_cm_stage (the shared helper)."""

    def __init__(self, status="succeeded", error=None):
        self.calls = []
        self.status = status
        self.error = error

    async def __call__(self, adapter, project_id, session_id, cm_tool,
                       work_dir, kind, **kwargs):
        self.calls.append({
            "project_id": project_id,
            "session_id": session_id,
            "tool": cm_tool,
            "kind": kind,
            "spec": kwargs.get("spec"),
        })
        return (
            {"id": "binding-1", "cm_type": cm_tool},
            {
                "id": "run-1",
                "status": self.status,
                "exit_code": 0 if self.status == "succeeded" else 1,
                "error": self.error,
            },
        )


BASE_STATE = {
    "messages": [],
    "id": "sess-cmlegs",
    "prompt": "stand up a web tier and configure it",
    "status": "CREATED",
    "current_iteration": 0,
    "max_iterations": 5,
    "retry_count": 0,
    "generated_code": "",
    "metadata": {"skip_clarify": True},
}


@pytest.fixture(autouse=True)
def isolate_workspace(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))


@pytest.fixture(autouse=True)
def _allow_apply_gate(monkeypatch):
    from human_loop.approval_service import ApprovalService

    async def _always_ok(self, session_id, latest_plan_sha256):
        return (True, "")

    monkeypatch.setattr(ApprovalService, "check_apply_gate", _always_ok)


@pytest.fixture(autouse=True)
def _allow_sim_guard(monkeypatch):
    from services import sim_profiles

    async def _always_floci_native(session_id):
        return sim_profiles.SimPolicy(
            sim_target="floci", sim_profile_id="floci-native", sim_enabled=True
        )

    monkeypatch.setattr(sim_profiles, "resolve_policy", _always_floci_native)


@pytest.fixture(autouse=True)
def _offline_db_and_adapter(monkeypatch):
    """Deterministic offline seams: unreadable job (election degrades to none),
    a non-None duck-typed adapter, and a recording run_cm_stage double."""
    import db.db_provider as db_provider_mod
    from services import cm_stages
    from agents import cm_stage_agent

    async def _uninitialized(session_id):
        raise RuntimeError("Database not initialized")

    monkeypatch.setattr(
        db_provider_mod, "db_provider",
        SimpleNamespace(adapter=None, get_generation_job=_uninitialized),
    )
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: object())


def build_orch(runner):
    fr = FakeRedis()
    svc = EventBroadcastService(redis_client=fr)
    o = WorkflowOrchestrator(event_broadcast=svc, agent_executor=None, tofu_runner=runner)
    return o, svc, fr


async def run_graph(o, state=None, recursion_limit=80):
    app = o._build_graph().compile()
    init = dict(BASE_STATE)
    if state:
        init.update(state)
    return await app.ainvoke(init, config={"configurable": {"thread_id": init["id"]},
                                           "recursion_limit": recursion_limit})


def payloads_on(fr, channel):
    out = []
    for ch, payload in fr.published:
        if ch == channel:
            out.append((payload.get("type") or payload.get("event_type"), payload))
    return out


def transitions(fr, sid="sess-cmlegs"):
    seen = []
    for ch, payload in fr.published:
        if ch != f"workflow:{sid}":
            continue
        etype = payload.get("type") or payload.get("event_type")
        if etype == EventType.PHASE_TRANSITION.value:
            data = payload.get("data") or {}
            seen.append((data.get("from_state"), data.get("to_state")))
    return seen


def stage_events(fr, sid="sess-cmlegs"):
    seen = []
    for ch, payload in fr.published:
        if ch != f"workflow:{sid}":
            continue
        etype = payload.get("type") or payload.get("event_type")
        if etype in (EventType.STAGE_STARTED.value, EventType.STAGE_FINISHED.value):
            data = payload.get("data") or {}
            seen.append((etype, data.get("stage")))
    return seen


COMPOSITE_META = {
    "skip_clarify": True,
    "project_id": "proj-1",
    "refined_spec": json.dumps(COMPOSITE_SPEC),
}


# ---------------------------------------------------------------------------
# Composite walk: converge -> verify, in order
# ---------------------------------------------------------------------------


async def test_composite_walks_configuring_then_verifying(monkeypatch):
    from agents import cm_stage_agent

    fake = RecordingCMRunner(status="succeeded")
    monkeypatch.setattr(cm_stage_agent, "run_cm_stage", fake)

    runner = ScriptedRunner()
    o, _, fr = build_orch(runner)
    result = await run_graph(o, {"metadata": dict(COMPOSITE_META)})

    assert result["status"] == SessionState.COMPLETED.value
    # Tofu sequence untouched; the CM legs added NO tofu commands.
    assert runner.commands() == ["fmt", "init", "validate", "plan", "apply", "validate"]
    # Converge BEFORE verify, spec-derived tool ("ansible") despite election none.
    assert [c["kind"] for c in fake.calls] == ["converge", "verify"]
    assert all(c["tool"] == "ansible" for c in fake.calls)
    assert all(c["project_id"] == "proj-1" for c in fake.calls)
    # Phase sequence through the CM legs.
    ts = transitions(fr)
    assert ("APPLYING", "CONFIGURING") in ts
    assert ("CONFIGURING", "VERIFYING") in ts
    assert ("VERIFYING", "TESTING") in ts
    # The legs broadcast their stages like existing nodes.
    stages = {stage for _, stage in stage_events(fr)}
    assert {"configure", "verify"} <= stages


# ---------------------------------------------------------------------------
# Legacy zero-diff: silent skip-routing
# ---------------------------------------------------------------------------


async def test_flat_session_skips_cm_legs_silently(monkeypatch):
    from agents import cm_stage_agent

    fake = RecordingCMRunner(status="succeeded")
    monkeypatch.setattr(cm_stage_agent, "run_cm_stage", fake)

    runner = ScriptedRunner()
    o, _, fr = build_orch(runner)
    result = await run_graph(o)  # BASE_STATE: no refined_spec, election none

    assert result["status"] == SessionState.COMPLETED.value
    assert fake.calls == []  # the helper never ran
    ts = transitions(fr)
    # applying -> testing DIRECTLY; no CONFIGURING/VERIFYING anywhere.
    assert ("APPLYING", "TESTING") in ts
    assert not any(s in ("CONFIGURING", "VERIFYING") for pair in ts for s in pair)
    # No configure/verify stage broadcasts (legacy tofu stages still do).
    stages = {stage for _, stage in stage_events(fr)}
    assert "configure" not in stages
    assert "verify" not in stages


async def test_composite_spec_without_project_escalates(monkeypatch):
    from agents import cm_stage_agent

    fake = RecordingCMRunner(status="succeeded")
    monkeypatch.setattr(cm_stage_agent, "run_cm_stage", fake)

    runner = ScriptedRunner()
    o, _, _ = build_orch(runner)
    meta = {"skip_clarify": True, "refined_spec": json.dumps(COMPOSITE_SPEC)}
    result = await run_graph(o, {"metadata": meta})

    assert result["status"] == SessionState.HUMAN_REVIEW.value
    assert fake.calls == []
    assert "project_id" in (result.get("escalation_reason") or "")


# ---------------------------------------------------------------------------
# Failure honesty
# ---------------------------------------------------------------------------


async def test_leg_failure_escalates_naming_both_layers(monkeypatch):
    from agents import cm_stage_agent

    fake = RecordingCMRunner(status="failed", error="exit_3")
    monkeypatch.setattr(cm_stage_agent, "run_cm_stage", fake)

    runner = ScriptedRunner()
    o, _, _ = build_orch(runner)
    result = await run_graph(o, {"metadata": dict(COMPOSITE_META)})

    assert result["status"] == SessionState.HUMAN_REVIEW.value
    reason = result.get("escalation_reason") or ""
    # Composite honesty: both live layers named; verify leg never ran.
    assert [c["kind"] for c in fake.calls] == ["converge"]
    assert "infrastructure APPLIED" in reason
    assert "NOT configured" in reason


# ---------------------------------------------------------------------------
# Routing parity (mirrors test_orchestrator_verify_loop.py:168 style)
# ---------------------------------------------------------------------------


def test_default_route_and_edges_parity():
    runner = ScriptedRunner()
    o, _, _ = build_orch(runner)

    assert o._default_route("applying") == "configuring"
    assert o._default_route("configuring") == "verifying"
    assert o._default_route("verifying") == "testing"
    assert o._default_route("testing") == "end"
    assert orch_mod._ADVANCE_TARGETS["applying"] == "configuring"

    app = o._build_graph().compile()
    edges = {(e.source, e.target) for e in app.get_graph().edges}
    # New CM-leg chain AND the preserved legacy direct edge.
    for pair in [("planning", "applying"), ("applying", "configuring"),
                 ("applying", "testing"), ("configuring", "verifying"),
                 ("verifying", "testing"), ("testing", "end")]:
        assert pair in edges, pair


def test_route_after_applying_router_logic():
    flat = {"metadata": {"refined_spec": json.dumps(
        {"resources": [{"type": "aws_s3_bucket"}]})}}
    comp = {"metadata": {"refined_spec": json.dumps(COMPOSITE_SPEC)}}
    assert _route_after_applying(dict(flat, route_hint="advance")) == "testing"
    assert _route_after_applying(dict(flat)) == "testing"
    assert _route_after_applying(dict(comp)) == "configuring"
    assert _route_after_applying(dict(comp, route_hint="human_review")) == "human_review"
    assert _route_after_applying(dict(comp, route_hint="fail")) == "fail"
    assert _route_after_applying(dict(comp, route_hint="repair")) == "repair"
    assert _route_after_applying(dict(comp, route_hint="rerun")) == "applying"


def test_session_state_enum_is_additive():
    assert SessionState.CONFIGURING.value == "CONFIGURING"
    assert SessionState.VERIFYING.value == "VERIFYING"
    from modules.workflow_engine.state_machine import VALID_TRANSITIONS

    assert SessionState.CONFIGURING in VALID_TRANSITIONS[SessionState.APPLYING]
    assert SessionState.TESTING in VALID_TRANSITIONS[SessionState.APPLYING]  # legacy kept
    assert VALID_TRANSITIONS[SessionState.CONFIGURING] == [
        SessionState.VERIFYING, SessionState.HUMAN_REVIEW, SessionState.FAILED,
    ]
    assert VALID_TRANSITIONS[SessionState.VERIFYING] == [
        SessionState.TESTING, SessionState.HUMAN_REVIEW, SessionState.FAILED,
    ]
