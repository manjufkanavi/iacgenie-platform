# SPDX-License-Identifier: MPL-2.0
"""VFY-4.2 observability regression tests.

Covers the verify-loop instrumentation added for VFY-4.2: the four new
Prometheus families and their recorders, the ``TofuRunner.run`` metrics
wrapper, the opt-in OTel exporter gating in ``utils.tracing``, the destroy
outcome classifier and the orchestrator repair-loop bookkeeping.

Offline by design: no OpenTofu binary, no Redis, no OTLP collector. Histogram
counts are read from the rendered exposition (what ``/api/metrics`` serves)
because this prometheus_client build synthesises ``_count`` at collection time
instead of exposing a per-child counter attribute.
"""

from typing import Any, Dict, List, Optional, Tuple

import pytest

from prometheus_client import REGISTRY, generate_latest

from services import sim_lifecycle
from services.tofu_runner import StageResult, TofuRunner
from utils import metrics as vfymetrics
from utils import tracing as tracing_mod

#: Label values used below are prefixed ``ut_`` so repeated runs and parallel
#: suites never collide with real traffic in the process-wide default registry.


# ---------------------------------------------------------------------------
# exposition helpers
# ---------------------------------------------------------------------------


def _exposition() -> str:
    """Render the default registry exactly like the /api/metrics endpoint."""
    return generate_latest(REGISTRY).decode("utf-8")


def _series(metric: str) -> List[Tuple[Dict[str, str], float]]:
    """Return ``[(labels, value)]`` for every rendered sample of ``metric``."""
    out: List[Tuple[Dict[str, str], float]] = []
    for line in _exposition().splitlines():
        if not line or line.startswith("#"):
            continue
        head, _, value = line.partition(" ")
        if head.endswith("}"):
            name, _, blob = head.partition("{")
            labels = {
                kv.split("=", 1)[0]: kv.split("=", 1)[1].strip('"')
                for kv in blob[:-1].split(",")
            }
        else:
            name, labels = head, {}
        if name == metric:
            out.append((labels, float(value)))
    return out


def _sample(metric: str, **want: str) -> float:
    """Value of one rendered sample; an absent sample reads as ``0.0``."""
    for labels, value in _series(metric):
        if all(labels.get(key) == val for key, val in want.items()):
            return value
    return 0.0


def _counter(collector: Any, **labels: str) -> float:
    """Current value of one labelled counter child."""
    return collector.labels(**labels)._value.get()


def _stage_result(ok: bool, diagnostics: Optional[List[Any]] = None) -> StageResult:
    """Hand-built :class:`StageResult` (no runner/subprocess involved)."""
    return StageResult(
        stage="validate",
        attempt=1,
        exit_code=0 if ok else 1,
        ok=ok,
        stdout_tail="",
        stderr_tail="" if ok else "some failure output",
        duration_ms=7,
        diagnostics=list(diagnostics or []),
    )


# ---------------------------------------------------------------------------
# 1. registration
# ---------------------------------------------------------------------------


def test_new_metric_families_registered():
    exposition = _exposition()
    for family in (
        "tofu_stage_duration_seconds",
        "repair_loops_total",
        "sim_apply_total",
        "sim_destroy_total",
    ):
        advertised = [
            line
            for line in exposition.splitlines()
            if line.startswith(f"# HELP {family} ")
            or line.startswith(f"# TYPE {family} ")
        ]
        assert advertised, f"{family} is not registered in the default REGISTRY"


# ---------------------------------------------------------------------------
# 2. counter recorders
# ---------------------------------------------------------------------------


def test_recorder_counters_increment():
    apply_before = _counter(vfymetrics.SIM_APPLY_TOTAL, outcome="ut_a")
    destroy_before = _counter(vfymetrics.SIM_DESTROY_TOTAL, outcome="ut_b")
    resolved_before = _counter(
        vfymetrics.REPAIR_LOOPS_TOTAL, stage="ut_stage", resolved="true"
    )
    unresolved_before = _counter(
        vfymetrics.REPAIR_LOOPS_TOTAL, stage="ut_stage", resolved="false"
    )

    vfymetrics.record_sim_apply("ut_a")
    vfymetrics.record_sim_destroy("ut_b")
    vfymetrics.record_repair_loop("ut_stage", True)
    vfymetrics.record_repair_loop("ut_stage", False)

    assert _counter(vfymetrics.SIM_APPLY_TOTAL, outcome="ut_a") - apply_before == (
        pytest.approx(1.0)
    )
    assert _counter(vfymetrics.SIM_DESTROY_TOTAL, outcome="ut_b") - destroy_before == (
        pytest.approx(1.0)
    )
    assert _counter(
        vfymetrics.REPAIR_LOOPS_TOTAL, stage="ut_stage", resolved="true"
    ) - resolved_before == pytest.approx(1.0)
    assert _counter(
        vfymetrics.REPAIR_LOOPS_TOTAL, stage="ut_stage", resolved="false"
    ) - unresolved_before == pytest.approx(1.0)

    # the bool really serialised into the "true"/"false" label vocabulary
    assert _sample(
        "repair_loops_total", stage="ut_stage", resolved="true"
    ) > 0.0
    assert _sample(
        "repair_loops_total", stage="ut_stage", resolved="false"
    ) > 0.0


# ---------------------------------------------------------------------------
# 3. histogram recorder
# ---------------------------------------------------------------------------


def test_record_tofu_stage_observes_histogram():
    stage, outcome = "ut_fmt", "success"
    child = vfymetrics.TOFU_STAGE_DURATION.labels(stage=stage, outcome=outcome)
    count_series = "tofu_stage_duration_seconds_count"

    count_before = _sample(count_series, stage=stage, outcome=outcome)
    sum_before = child._sum.get()

    vfymetrics.record_tofu_stage(stage, outcome, 2.5)

    assert _sample(count_series, stage=stage, outcome=outcome) - count_before == (
        pytest.approx(1.0)
    )
    assert child._sum.get() - sum_before == pytest.approx(2.5)

    # a negative duration is clamped: it still counts, but adds nothing to sum
    neg_outcome = "error"
    neg_child = vfymetrics.TOFU_STAGE_DURATION.labels(stage=stage, outcome=neg_outcome)
    neg_count_before = _sample(count_series, stage=stage, outcome=neg_outcome)
    neg_sum_before = neg_child._sum.get()

    vfymetrics.record_tofu_stage(stage, neg_outcome, -1.0)

    assert _sample(count_series, stage=stage, outcome=neg_outcome) - neg_count_before == (
        pytest.approx(1.0)
    )
    assert neg_child._sum.get() == pytest.approx(neg_sum_before)


# ---------------------------------------------------------------------------
# 4. outcome classification
# ---------------------------------------------------------------------------


def test_metric_outcome_classification():
    assert TofuRunner._metric_outcome(_stage_result(True)) == "success"
    assert (
        TofuRunner._metric_outcome(
            _stage_result(False, [{"message": "validate timed out after 30s"}])
        )
        == "timeout"
    )
    assert (
        TofuRunner._metric_outcome(_stage_result(False, [{"message": "syntax error"}]))
        == "error"
    )
    assert TofuRunner._metric_outcome(_stage_result(False, [])) == "error"


# ---------------------------------------------------------------------------
# 5. TofuRunner.run wrapper
# ---------------------------------------------------------------------------


async def test_run_wrapper_records_success_and_error():
    # The wrapper only touches ``_run_impl``/``_metric_outcome``, so a bare
    # instance (no __init__ state) is enough.
    runner = object.__new__(TofuRunner)
    forwarded: List[Tuple[Any, ...]] = []
    results: Dict[str, StageResult] = {}

    async def fake_run(
        session_id, command, attempt=1, timeout=None, extra_env=None
    ):
        forwarded.append((session_id, command, attempt, timeout, extra_env))
        return results[command]

    runner._run_impl = fake_run

    cases = [
        ("ut_wrap_success", _stage_result(True), "success"),
        (
            "ut_wrap_timeout",
            _stage_result(False, [{"message": "plan timed out after 300s"}]),
            "timeout",
        ),
        ("ut_wrap_error", _stage_result(False, [{"message": "bad syntax"}]), "error"),
    ]
    for command, result, expected in cases:
        result.stage = command  # the wrapper labels with ``result.stage or command``
        results[command] = result
        before = _sample(
            "tofu_stage_duration_seconds_count", stage=command, outcome=expected
        )

        returned = await runner.run("sess-vfy42", command)

        assert returned is result
        assert (
            _sample(
                "tofu_stage_duration_seconds_count", stage=command, outcome=expected
            )
            - before
            == pytest.approx(1.0)
        )

    # arguments are forwarded verbatim to the implementation
    assert forwarded[0] == ("sess-vfy42", "ut_wrap_success", 1, None, None)
    results["ut_wrap_forwarding"] = _stage_result(True)
    await runner.run(
        "sess-vfy42",
        "ut_wrap_forwarding",
        attempt=3,
        timeout=9.5,
        extra_env={"K": "V"},
    )
    assert forwarded[-1] == (
        "sess-vfy42",
        "ut_wrap_forwarding",
        3,
        9.5,
        {"K": "V"},
    )


# ---------------------------------------------------------------------------
# 6./7. tracing gating
# ---------------------------------------------------------------------------


def test_init_tracing_disabled_without_endpoint(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    previous = tracing_mod._tracer
    try:
        tracing_mod._tracer = None
        tracing_mod.init_tracing()
        assert isinstance(tracing_mod._tracer, tracing_mod._NoOpTracer)
    finally:
        tracing_mod._tracer = previous


def test_init_tracing_enabled_with_endpoint(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4317")
    previous = tracing_mod._tracer
    try:
        tracing_mod._tracer = None
        tracing_mod.init_tracing()
        assert not isinstance(tracing_mod._tracer, tracing_mod._NoOpTracer)
    finally:
        tracing_mod._tracer = previous


# ---------------------------------------------------------------------------
# 8. destroy outcome mapping
# ---------------------------------------------------------------------------


def test_destroy_metric_outcome_mapping():
    table = [
        ({"already_destroyed": True}, "skipped"),
        ({"status": "destroy_in_progress"}, "in_progress"),
        ({"status": "destroyed"}, "success"),
        ({"status": "destroy_failed"}, "failure"),
        ({"ok": True}, "success"),
        (None, "failure"),
        ({}, "failure"),
    ]
    for descriptor, expected in table:
        assert sim_lifecycle._destroy_metric_outcome(descriptor) == expected, descriptor


# ---------------------------------------------------------------------------
# 9. repair-loop bookkeeping
# ---------------------------------------------------------------------------


def test_close_repair_metric_concludes_once():
    # Imported lazily: pulls langgraph, which the rest of this file does not need.
    from modules.workflow_engine import orchestrator as orch_mod

    stage = "validate"
    before = _counter(
        vfymetrics.REPAIR_LOOPS_TOTAL, stage=stage, resolved="true"
    )
    meta: Dict[str, Any] = {"repaired_stages": [stage]}

    orch_mod._close_repair_metric(meta, stage, resolved=True)

    assert _counter(
        vfymetrics.REPAIR_LOOPS_TOTAL, stage=stage, resolved="true"
    ) - before == pytest.approx(1.0)
    assert stage not in meta["repaired_stages"]

    # concluding twice must not double count
    orch_mod._close_repair_metric(meta, stage, resolved=True)
    assert _counter(
        vfymetrics.REPAIR_LOOPS_TOTAL, stage=stage, resolved="true"
    ) - before == pytest.approx(1.0)

    # a stage outside the open set is a silent no-op
    ghost_before = _counter(
        vfymetrics.REPAIR_LOOPS_TOTAL, stage="ut_ghost", resolved="true"
    )
    orch_mod._close_repair_metric({"repaired_stages": [stage]}, "ut_ghost", resolved=True)
    orch_mod._close_repair_metric({}, "ut_ghost", resolved=True)
    assert (
        _counter(vfymetrics.REPAIR_LOOPS_TOTAL, stage="ut_ghost", resolved="true")
        == ghost_before
    )
