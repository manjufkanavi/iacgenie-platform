# SPDX-License-Identifier: MPL-2.0
"""Prometheus metrics for pipeline execution."""

from prometheus_client import Counter, Histogram, Gauge, generate_latest, REGISTRY

# Pipeline lifecycle metrics

PIPELINE_CREATED = Counter(
    "pipeline_created_total",
    "Total pipelines created",
    ["tenant_id"],
)

PIPELINE_COMPLETED = Counter(
    "pipeline_completed_total",
    "Total pipelines completed successfully",
    ["tenant_id"],
)

PIPELINE_FAILED = Counter(
    "pipeline_failed_total",
    "Total pipelines that failed",
    ["tenant_id"],
)

# Phase transition metric

PHASE_TRANSITION = Counter(
    "pipeline_phase_transition_total",
    "Phase transitions in pipelines",
    ["from_phase", "to_phase"],
)

# Duration metrics

PIPELINE_DURATION = Histogram(
    "pipeline_duration_seconds",
    "Pipeline execution duration from start to completion",
    ["final_phase"],
)

AGENT_EXECUTION_TIME = Histogram(
    "agent_execution_seconds",
    "Agent execution time per phase",
    ["agent_type", "phase"],
)

# Error metrics

ERROR_COUNT = Counter(
    "pipeline_error_total",
    "Pipeline errors by severity and category",
    ["severity", "category"],
)

# Active pipeline gauge

ACTIVE_PIPELINES = Gauge(
    "active_pipelines",
    "Number of currently running pipelines",
)


def init_metrics() -> None:
    """Register all metrics with the Prometheus registry."""
    # Metrics are auto-registered on creation; this is a no-op placeholder
    # for explicit initialization if needed in the future.
    pass


def get_metrics() -> bytes:
    """Return Prometheus-formatted metrics string."""
    return generate_latest(REGISTRY)


def record_phase_transition(from_phase: str, to_phase: str) -> None:
    PHASE_TRANSITION.labels(from_phase=from_phase, to_phase=to_phase).inc()


def record_agent_execution(
    agent_type: str, phase: str, duration_seconds: float
) -> None:
    AGENT_EXECUTION_TIME.labels(agent_type=agent_type, phase=phase).observe(
        duration_seconds
    )


def record_error(severity: str, category: str) -> None:
    ERROR_COUNT.labels(severity=severity, category=category).inc()


# Generation metrics
GENERATION_COUNT = Counter(
    "iacgenie_generations_total",
    "Total generations by provider",
    ["provider", "status"],
)

GENERATION_DURATION = Histogram(
    "iacgenie_generation_duration_seconds",
    "Time to complete a generation",
    ["provider"],
)

TOKEN_USAGE = Histogram(
    "iacgenie_token_usage",
    "Tokens used per generation",
    ["type"],  # prompt, completion, total
)

ACTIVE_GENERATIONS = Gauge(
    "iacgenie_active_generations",
    "Currently running generations",
)

CONNECTION_COUNT = Gauge(
    "iacgenie_websocket_connections",
    "Connected WebSocket clients",
)


# ---------------------------------------------------------------------------
# VFY-4.2: OpenTofu verify-loop observability
#
# Served through the existing public /api/metrics endpoint: services.
# metrics_service.generate_latest() renders the process-wide default
# prometheus REGISTRY, so registering here is sufficient. Every recorder is
# called from best-effort try/except at its call site — instrumentation must
# never break a pipeline or stage run.
# ---------------------------------------------------------------------------

TOFU_STAGE_DURATION = Histogram(
    "tofu_stage_duration_seconds",
    "Duration of OpenTofu stage executions (fmt/init/validate/plan/apply/destroy)",
    ["stage", "outcome"],  # outcome: success | error | timeout
    buckets=(0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)

REPAIR_LOOPS_TOTAL = Counter(
    "repair_loops_total",
    "LLM self-repair loops concluded, keyed by stage and resolution",
    ["stage", "resolved"],  # resolved: "true" | "false"
)

SIM_APPLY_TOTAL = Counter(
    "sim_apply_total",
    "Simulated (Floci) apply attempts by outcome",
    ["outcome"],  # success | failure | refused
)

SIM_DESTROY_TOTAL = Counter(
    "sim_destroy_total",
    "Simulated (Floci) destroy lifecycles by outcome",
    ["outcome"],  # success | failure | skipped | in_progress
)


def record_tofu_stage(stage: str, outcome: str, duration_seconds: float) -> None:
    """Observe one OpenTofu stage execution duration."""
    TOFU_STAGE_DURATION.labels(stage=stage, outcome=outcome).observe(
        max(float(duration_seconds), 0.0)
    )


def record_repair_loop(stage: str, resolved: bool) -> None:
    """Count one concluded repair loop for ``stage``."""
    REPAIR_LOOPS_TOTAL.labels(stage=stage, resolved="true" if resolved else "false").inc()


def record_sim_apply(outcome: str) -> None:
    """Count one simulated-apply attempt outcome."""
    SIM_APPLY_TOTAL.labels(outcome=outcome).inc()


def record_sim_destroy(outcome: str) -> None:
    """Count one simulated-destroy lifecycle outcome."""
    SIM_DESTROY_TOTAL.labels(outcome=outcome).inc()
