# SPDX-License-Identifier: MPL-2.0
"""F2.4 drift scheduler WIRING - the schedule must be published AND consumable.

``test_drift_scheduler.py`` proves the scheduler's LOGIC: due-arithmetic,
deterministic jitter, refresh-only probing, contained failures. Nothing there
proves the sweep is ever TRIGGERED, or that the tasks it dispatches land where a
worker is listening - and that blindness is exactly the defect this card closed.
A mis-wired beat and a working beat produce identical call graphs, so the only
place the difference is observable is the configuration and the deployment
surfaces.

Three contracts, all STATIC (no broker, no database, no fixtures - import the
real celery app and read what it was configured with):

  1. PUBLICATION - ``celery_app.conf.beat_schedule`` still carries
     ``drift-scan-all`` on a ``*/5`` crontab carrying its self-imposed lease, and
     registering it evicted no other workstream's beat;
  2. ROUTING - both ``drift_scan_all`` and ``drift_scan_workspace`` resolve to
     the dedicated ``drift`` queue THROUGH THE APP'S OWN ROUTER, the fan-out call
     site passes no competing ``queue=`` (one source of truth), and the named
     neighbours kept their own lanes;
  3. CONSUMPTION - the deployment surfaces ask for that queue and run exactly one
     publisher: the compose worker's ``-Q`` list and the Kubernetes worker's
     ``--queues`` both name ``drift``, a beat service/manifest exists in both,
     and nothing (compose ``scale:``, k8s replicas/rollout strategy, an HPA) can
     multiply it.

Regression guarded here: drift tasks published to ``default`` while every worker
subscribed to named queues only - the sweep would report success having probed
nothing, forever.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_beat_routing.py -q
"""

import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
REPO_ROOT = BACKEND_ROOT.parent.parent  # repo root
COMPOSE_BASE = REPO_ROOT / "infra" / "docker-compose" / "docker-compose.base.yml"
K8S_WORKER = REPO_ROOT / "platform" / "base" / "worker-deployment.yaml"
K8S_BEAT = REPO_ROOT / "platform" / "base" / "beat-deployment.yaml"
K8S_OVERLAYS = REPO_ROOT / "platform" / "overlays"

sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
from celery_worker import celery_app  # noqa: E402

SWEEP_ENTRY = "drift-scan-all"
SWEEP_TASK = "celery_worker.drift_scan_all"
CHILD_TASK = "celery_worker.drift_scan_workspace"
DRIFT_TASKS = (SWEEP_TASK, CHILD_TASK)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolved_queue(task_name: str) -> str:
    """The queue Celery would REALLY publish ``task_name`` to.

    Asked of the app's own router rather than read out of ``conf.task_routes``:
    the router is what turns a route into a destination, so a misspelled route
    key or a stray wildcard fails here too instead of passing unnoticed.
    """
    route = celery_app.amqp.router.route({"task": task_name}, task_name)
    entity = route.get("queue")
    return str(getattr(entity, "name", "") or "")


def _default_queue() -> str:
    """Whatever ``default`` is called in this Celery install (historically both)."""
    return str(celery_app.conf.task_default_queue or "celery")


def _flat(lines: List[str]) -> List[str]:
    """Comment-free, indentation-free lines: enough for membership checks."""
    return [line.strip() for line in lines if not line.strip().startswith("#")]


def _service_block(service_name: str) -> List[str]:
    """Raw YAML lines of one service in the compose base file.

    Raises ValueError when the service is absent - for the beat that IS the
    assertion (no publisher, no drift), stated once here instead of repeated.
    """
    lines = COMPOSE_BASE.read_text(encoding="utf-8").splitlines()
    marker = "  {}:".format(service_name)
    start = next((i for i, line in enumerate(lines) if line.rstrip() == marker), None)
    if start is None:
        raise ValueError("{} not declared in {}".format(service_name, COMPOSE_BASE.name))

    block: List[str] = []
    for line in lines[start + 1 :]:
        # Next sibling service: exactly two spaces of indent, then a key.
        if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
            break
        block.append(line)
    return block


def _value_after(lines: List[str], flag: str) -> str:
    """Scalar that follows ``flag`` inside a YAML block sequence."""
    flat = _flat(lines)
    return flat[flat.index(flag) + 1].removeprefix("- ").strip("\"'")


def _scalar_list_under(lines: List[str], key: str) -> List[str]:
    """Scalars of the YAML sequence that follows ``key:`` (comments removed)."""
    flat = _flat(lines)
    index = flat.index(key)
    items: List[str] = []
    for line in flat[index + 1 :]:
        if not line.startswith("- "):
            break
        items.append(line[len("- "):].strip("\"'"))
    return items


# ---------------------------------------------------------------------------
# 1. Publication - beat actually holds the sweep
# ---------------------------------------------------------------------------


def test_drift_sweep_is_published_on_a_five_minute_crontab():
    """The headline requirement: SOMETHING periodically asks who is due."""
    entry = celery_app.conf.beat_schedule[SWEEP_ENTRY]

    assert entry["task"] == SWEEP_TASK
    assert SWEEP_TASK in celery_app.tasks  # a beat entry naming a ghost is noise

    schedule = entry["schedule"]
    assert schedule._orig_minute == celery_worker.DRIFT_SWEEP_MINUTES == "*/5"
    # Expanded form too: twelve distinct firing minutes per hour, i.e. finer than
    # the FASTEST legal cadence (1h), so a narrowed interval is honoured within
    # minutes without anybody editing a schedule.
    assert sorted(int(minute) for minute in schedule.minute) == list(range(0, 60, 5))


def test_sweep_entry_carries_its_self_imposed_lease():
    """An obsolete sweep must expire rather than pile up behind a slow broker."""
    options: Dict[str, Any] = celery_app.conf.beat_schedule[SWEEP_ENTRY]["options"]

    assert options["expires"] == celery_worker.DRIFT_SWEEP_LEASE_SECONDS == 600


def test_registering_the_drift_beat_evicted_nobody_elses():
    """Parallel workstreams share one beat_schedule; merging is mandatory."""
    schedule = celery_app.conf.beat_schedule

    assert SWEEP_ENTRY in schedule
    assert "state-retention-cleanup" in schedule  # F2.3's nightly prune survived


# ---------------------------------------------------------------------------
# 2. Routing - the tasks land on a lane somebody drains
# ---------------------------------------------------------------------------


def test_both_drift_tasks_are_registered_and_routed_to_the_drift_queue():
    routes: Dict[str, Any] = celery_app.conf.task_routes or {}

    for task_name in DRIFT_TASKS:
        assert task_name in celery_app.tasks
        assert routes[task_name] == {"queue": celery_worker.DRIFT_TASK_QUEUE}
        assert _resolved_queue(task_name) == "drift"

    assert celery_worker.DRIFT_TASK_QUEUE == "drift"


def test_neither_drift_task_is_orphaned_on_the_default_queue():
    """THE regression: routed nowhere-consumed means zero scans, quietly."""
    default = _default_queue()

    for task_name in DRIFT_TASKS:
        resolved = _resolved_queue(task_name)
        assert resolved != default
        assert resolved != "default"
        assert resolved == "drift"


def test_named_neighbours_kept_their_own_lanes():
    """Adding drift routes must not reshuffle the queues that already work."""
    assert _resolved_queue("celery_worker.execute_pipeline_phase") == "pipeline_phases"
    assert _resolved_queue("celery_worker.generate_code_as_celery_task") == "generations"
    assert _resolved_queue("celery_worker.cm_converge") == "cm"
    assert _resolved_queue("celery_worker.cm_verify") == "cm"


def test_sweep_fan_out_defers_to_routing_instead_of_restating_it(monkeypatch: pytest.MonkeyPatch):
    """Dispatch passes no ``queue=``: ``task_routes`` stays the single source.

    ``drift_scan_all`` is published BY BEAT, so a call-site keyword could never
    cover it; driving the real task body here proves the child inherits its lane
    from configuration rather than from whichever call site remembered to ask.
    """
    from services.drift import scheduler

    due = [
        {
            "workspace_id": "ws-alpha",
            "project_id": "proj-alpha",
            "interval_hours": 24.0,
            "next_scan_after": None,
        }
    ]
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: None)
    monkeypatch.setattr(scheduler, "enumerate_due_workspaces", lambda adapter, now=None: due)
    monkeypatch.setattr(scheduler, "stagger_window_seconds", lambda intervals: 0.0)

    dispatched: List[Tuple[tuple, Dict[str, Any]]] = []
    monkeypatch.setattr(
        celery_worker.drift_scan_workspace,
        "apply_async",
        lambda *args, **kwargs: dispatched.append((args, kwargs)),
    )

    summary = celery_worker.drift_scan_all.apply().get()

    assert summary == {"ws-alpha": {"enqueued": True, "delay": 0.0}}
    assert len(dispatched) == 1
    args, kwargs = dispatched[0]
    assert (args or kwargs.get("args", ())) == tuple(due)
    assert "queue" not in kwargs
    # ...and the lane that implicit choice resolves to is the consumed one.
    assert _resolved_queue(CHILD_TASK) == celery_worker.DRIFT_TASK_QUEUE


# ---------------------------------------------------------------------------
# 3. Consumption - the deployment surfaces honour the routing
# ---------------------------------------------------------------------------


def test_compose_worker_subscribes_to_the_drift_queue():
    block = _service_block("iacgenie-celery-worker")

    consumed = _value_after(block, "- -Q")
    queues = [queue for queue in consumed.split(",")]
    assert "drift" in queues
    assert "pipeline_phases" in queues  # the original lanes are still claimed


def test_compose_runs_a_beat_publisher_that_executes_nothing():
    block = _service_block("iacgenie-celery-beat")
    command = _scalar_list_under(block, "command:")

    assert command[:4] == ["celery", "-A", "celery_worker:celery_app", "beat"]
    # Required, not cosmetic: beat's default scheduler file sits in the workdir,
    # which may be read-only in this image.
    assert "-s" in command and "/tmp/celerybeat-schedule" in command
    # Liveness for a process with no RPC surface is its pidfile.
    assert "--pidfile=/tmp/celerybeat.pid" in command
    # No `--detach`: inject-secrets.sh execs its payload, so a daemonised beat
    # would exit instantly and the container would flap.
    assert "--detach" not in command
    # It runs no task, so it gets no authority: no socket, no workspace mount.
    joined = "\n".join(_flat(block))
    assert "docker.sock" not in joined
    assert "iacgenie_workspaces" not in joined
    assert not [line for line in _flat(block) if line.startswith("ports:")]


def test_compose_declares_exactly_one_beat_publisher():
    """Two beats double-publish every tick; compose must offer no way to scale."""
    block = _service_block("iacgenie-celery-beat")

    assert not [line for line in _flat(block) if line.startswith("scale:")]


def test_k8s_worker_subscribes_to_the_drift_queue():
    lines = _flat(K8S_WORKER.read_text(encoding="utf-8").splitlines())
    queues_line = next(line for line in lines if line.startswith("- --queues="))

    queues = queues_line.split("--queues=", 1)[1].split(",")
    assert "drift" in queues


def test_k8s_beat_is_a_single_recreate_publisher_with_no_mounts():
    """Its own Deployment precisely because the worker rolls out with a surge."""
    text = K8S_BEAT.read_text(encoding="utf-8")
    lines = _flat(text.splitlines())
    command = _scalar_list_under(lines, "command:")

    assert "name: iacgenie-celery-beat" in lines
    assert "replicas: 1" in lines
    assert "type: Recreate" in lines
    assert not [line for line in lines if "rollingUpdate" in line or "maxSurge" in line]
    assert command[:4] == ["celery", "-A", "celery_worker", "beat"]
    assert "-s" in command and "/tmp/celerybeat-schedule" in command
    assert "--pidfile=/tmp/celerybeat.pid" in command
    # Not RPC-reachable: `inspect ping` would never answer, so both probes watch
    # the pidfile instead.
    assert sum(1 for line in lines if "kill -0" in line) == 2
    # Unlike the worker it needs no sandbox tree, and no Docker socket either.
    assert "volumeMounts" not in text
    assert "docker.sock" not in text


def test_k8s_beat_manifest_structure_when_pyyaml_happens_to_be_installed():
    """Skipped (never failed) where PyYAML is absent - it is not a dependency."""
    yaml = pytest.importorskip("yaml")

    document = yaml.safe_load(K8S_BEAT.read_text(encoding="utf-8"))
    pod_spec = document["spec"]["template"]["spec"]
    container = pod_spec["containers"][0]

    assert document["kind"] == "Deployment"
    assert document["metadata"]["name"] == "iacgenie-celery-beat"
    assert document["spec"]["replicas"] == 1
    assert document["spec"]["strategy"] == {"type": "Recreate"}
    assert document["spec"]["selector"]["matchLabels"] == {"app": "iacgenie-celery-beat"}
    assert pod_spec["terminationGracePeriodSeconds"] == 10
    assert container["name"] == "celery-beat"
    assert container["command"][:4] == ["celery", "-A", "celery_worker", "beat"]
    # Each envFrom entry carries exactly one of the two kinds.
    assert {(kind, item[kind]["name"]) for item in container["envFrom"] for kind in item} == {
        ("configMapRef", "iacgenie-config"),
        ("secretRef", "iacgenie-secrets"),
    }
    assert container["resources"]["requests"] == {"cpu": "50m", "memory": "128Mi"}
    assert container["resources"]["limits"] == {"cpu": "250m", "memory": "256Mi"}
    assert container["securityContext"] == {
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
    }
    assert "volumeMounts" not in container
    assert "volumes" not in pod_spec
    for probe_name in ("readinessProbe", "livenessProbe"):
        assert container[probe_name]["exec"]["command"][-1].startswith("kill -0")


def test_no_autoscaler_can_multiply_the_beat():
    """An HPA aimed at the beat would reintroduce double-publication."""
    manifests = sorted(K8S_OVERLAYS.glob("*/*.yaml")) if K8S_OVERLAYS.is_dir() else []

    offenders = [
        path.name
        for path in manifests
        if "HorizontalPodAutoscaler" in path.read_text(encoding="utf-8")
        and "iacgenie-celery-beat" in path.read_text(encoding="utf-8")
    ]

    assert offenders == [], "autoscalers must not target the beat: " + ", ".join(offenders)
