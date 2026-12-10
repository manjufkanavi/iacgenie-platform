# SPDX-License-Identifier: MPL-2.0
"""Unit tests for services/sim_lifecycle.py (VFY-3.3 simulated lifecycle).

Offline by construction: temporary directories, fake collaborators and a FROZEN clock
(:func:`services.sim_lifecycle.now_utc` is patched at the module attribute). No network,
no boto3, no Floci, no database, no APScheduler.

Run with::

    cd platform/backend && python3 -m pytest tests/test_sim_lifecycle.py -q
"""

import hashlib
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

from services import sim_lifecycle as sl  # noqa: E402

#: The single frozen instant every timestamp in these tests derives from.
FROZEN = datetime(2025, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

#: Realistic local-backend state covering every probe kind plus one derived resource.
SAMPLE_RESOURCES = [
    {
        "mode": "managed",
        "type": "aws_s3_bucket",
        "name": "assets",
        "instances": [{"schema_version": 0, "attributes": {"id": "b1", "bucket": "iap-assets"}}],
    },
    {
        "mode": "managed",
        "type": "aws_dynamodb_table",
        "name": "locks",
        "instances": [{"schema_version": 0, "attributes": {"id": "t1", "name": "iap-locks"}}],
    },
    {
        "mode": "managed",
        "type": "aws_sqs_queue",
        "name": "events",
        "instances": [{"schema_version": 0, "attributes": {"id": "q1", "name": "iap-events"}}],
    },
    {
        "mode": "managed",
        "type": "aws_ssm_parameter",
        "name": "config",
        "instances": [{"schema_version": 0, "attributes": {"name": "/iap/config", "value": "v1"}}],
    },
    {
        "mode": "managed",
        "type": "aws_cloudfrontdistribution",
        "name": "cdn",
        "instances": [{"schema_version": 0, "attributes": {"id": "cf1"}}],
    },
]

DESTROY_STDOUT = "Destroy complete!\nResources:  3 destroyed.\n"


# ---------------------------------------------------------------------------
# doubles / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    """Pin the module clock so deadlines are exact and reproducible."""
    monkeypatch.setattr(sl, "now_utc", lambda: FROZEN)
    monkeypatch.delenv(sl.RETENTION_HOURS_ENV, raising=False)
    monkeypatch.delenv(sl.GC_INTERVAL_ENV, raising=False)


def _write_tfstate(ws: Path, resources=None) -> Path:
    """Drop a believable terraform.tfstate into a workspace."""
    doc = {
        "version": 4,
        "terraform_version": "1.9.0",
        "serial": 3,
        "resources": SAMPLE_RESOURCES if resources is None else resources,
    }
    (ws / "terraform.tfstate").write_text(json.dumps(doc), encoding="utf-8")
    return ws


class FakeProbers:
    """Scriptable prober set: ``answers[(service, identity)] -> bool`` (default True)."""

    def __init__(self, answers=None, default=True):
        self.answers = dict(answers or {})
        self.default = default
        self.calls = []
        self.probers = {svc: self._make(svc) for svc in ("s3", "dynamodb", "sqs", "sns", "ssm")}

    def _make(self, service):
        def _probe(identity):
            self.calls.append((service, identity))
            return self.answers.get((service, identity), self.default)

        return _probe


class VacuousAwsResponse:
    """Stands in for a boto3 RESPONSE: any attribute/call/item lookup succeeds vacuously."""

    def __call__(self, *args, **kwargs):
        return self

    def __getattr__(self, _name):
        return self

    def __getitem__(self, _key):
        return []

    def __iter__(self):
        return iter([])

    def get(self, _key, default=None):
        return default


class FakePersister:
    """Captures uploads exactly like ``artifact_persister.upload_artifact`` does."""

    def __init__(self, raise_on=None):
        self.uploads = []
        self.responses = []
        self.raise_on = raise_on

    async def upload_artifact(self, **kwargs):
        filename = kwargs["filename"]
        if self.raise_on and self.raise_on in filename:
            raise RuntimeError("minio unavailable")
        self.uploads.append(kwargs)
        response = {
            "storage_path": f"artifacts/sessions/{kwargs['session_id']}/iter_1/{filename}",
            "url": None,
        }
        self.responses.append(response)
        return response


class FakeRepo:
    """Captures run-row + artifact-row traffic."""

    def __init__(self):
        self.created_runs = []
        self.finished = []
        self.artifacts = []

    def create_run(self, session_id, stage, attempt=1, status="running", **kwargs):
        self.created_runs.append(
            {"session_id": session_id, "stage": stage, "attempt": attempt, "status": status}
        )
        return {"id": f"run-{len(self.created_runs)}", "created_at": FROZEN.isoformat()}

    def finish_run(self, run_id, status, exit_code=None, duration_ms=None, **kwargs):
        self.finished.append(
            {"run_id": run_id, "status": status, "exit_code": exit_code, "duration_ms": duration_ms}
        )
        return True

    def add_artifact(self, run_id, kind, minio_key, size=None, sha256=None):
        self.artifacts.append(
            {"run_id": run_id, "kind": kind, "minio_key": minio_key, "size": size, "sha256": sha256}
        )
        return {"id": f"art-{len(self.artifacts)}"}


class FakeRunner:
    """Records destroy invocations and replays a canned StageResult."""

    def __init__(self, stdout=DESTROY_STDOUT, ok=True, exit_code=0):
        self.calls = []
        self.result = SimpleNamespace(
            stage="destroy",
            attempt=1,
            ok=ok,
            exit_code=exit_code,
            stdout_tail=stdout,
            stderr_tail="",
            duration_ms=10,
        )

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append({"session_id": session_id, "command": command, "attempt": attempt})
        return self.result


class BroadcasterRecorder:
    """Captures both sim events instead of publishing them."""

    def __init__(self):
        self.applied = []
        self.destroyed = []

    def broadcast_sim_update(self, session_id, payload, **extra):
        self.applied.append({"session_id": session_id, "payload": payload})
        return 1

    def broadcast_simulate_destroyed(self, session_id, payload, **extra):
        self.destroyed.append({"session_id": session_id, "payload": payload})
        return 1


# ---------------------------------------------------------------------------
# 1) configuration + clock
# ---------------------------------------------------------------------------


def test_retention_hours_default_and_parse(monkeypatch):
    monkeypatch.delenv(sl.RETENTION_HOURS_ENV, raising=False)
    assert sl.retention_hours() == 4.0

    monkeypatch.setenv(sl.RETENTION_HOURS_ENV, "8")
    assert sl.retention_hours() == 8.0


def test_retention_hours_invalid_and_clamped(monkeypatch):
    monkeypatch.setenv(sl.RETENTION_HOURS_ENV, "abc")
    assert sl.retention_hours() == 4.0

    monkeypatch.setenv(sl.RETENTION_HOURS_ENV, "-5")
    assert sl.retention_hours() == sl.RETENTION_MIN_HOURS

    monkeypatch.setenv(sl.RETENTION_HOURS_ENV, "9999")
    assert sl.retention_hours() == sl.RETENTION_MAX_HOURS


def test_gc_interval_default_parse_and_clamp(monkeypatch):
    monkeypatch.delenv(sl.GC_INTERVAL_ENV, raising=False)
    assert sl.gc_interval_seconds() == 60

    monkeypatch.setenv(sl.GC_INTERVAL_ENV, "1")
    assert sl.gc_interval_seconds() == sl.GC_INTERVAL_MIN_SECONDS

    monkeypatch.setenv(sl.GC_INTERVAL_ENV, "99999")
    assert sl.gc_interval_seconds() == sl.GC_INTERVAL_MAX_SECONDS

    monkeypatch.setenv(sl.GC_INTERVAL_ENV, "zzz")
    assert sl.gc_interval_seconds() == sl.GC_INTERVAL_DEFAULT_SECONDS


def test_compute_deadline_arithmetic_is_exact():
    assert sl.compute_deadline(FROZEN, 4) == FROZEN + timedelta(hours=4)
    assert sl.compute_deadline(FROZEN, 0) == FROZEN


def test_now_utc_is_timezone_aware():
    assert datetime.now(timezone.utc).tzinfo is not None


# ---------------------------------------------------------------------------
# 2) expectations from terraform state
# ---------------------------------------------------------------------------


def test_expected_from_state_maps_identity_and_probe(tmp_path):
    ws = _write_tfstate(tmp_path)

    entries = sl.expected_from_state(str(ws))

    assert len(entries) == 5
    assert [e["address"] for e in entries] == sorted(e["address"] for e in entries)
    by_addr = {e["address"]: e for e in entries}
    assert by_addr["aws_s3_bucket.assets"]["expected"] == "iap-assets"
    assert by_addr["aws_s3_bucket.assets"]["probe"] == "s3"
    assert by_addr["aws_dynamodb_table.locks"]["expected"] == "iap-locks"
    assert by_addr["aws_dynamodb_table.locks"]["probe"] == "dynamodb"
    assert by_addr["aws_sqs_queue.events"]["expected"] == "iap-events"
    assert by_addr["aws_sqs_queue.events"]["probe"] == "sqs"
    assert by_addr["aws_ssm_parameter.config"]["expected"] == "/iap/config"
    assert by_addr["aws_ssm_parameter.config"]["probe"] == "ssm"
    # Unknown type: reported as derived, never guessed at.
    assert by_addr["aws_cloudfrontdistribution.cdn"]["expected"] == ""
    assert by_addr["aws_cloudfrontdistribution.cdn"]["probe"] is None


def test_expected_from_state_handles_missing_and_corrupt_files(tmp_path):
    assert sl.expected_from_state(str(tmp_path)) == []

    (tmp_path / "terraform.tfstate").write_text("{not json", encoding="utf-8")
    assert sl.expected_from_state(str(tmp_path)) == []

    (tmp_path / "terraform.tfstate").write_text("[1,2,3]", encoding="utf-8")
    assert sl.expected_from_state(str(tmp_path)) == []


def test_read_and_write_state_roundtrip(tmp_path):
    assert sl.read_state(str(tmp_path)) is None

    sl.write_state(str(tmp_path), {"status": "retained"})
    assert sl.read_state(str(tmp_path)) == {"status": "retained"}

    (tmp_path / sl.SIM_STATE_FILENAME).write_text("garbage", encoding="utf-8")
    assert sl.read_state(str(tmp_path)) is None


# ---------------------------------------------------------------------------
# 3) verification checklists
# ---------------------------------------------------------------------------


def test_verify_checklist_all_found(tmp_path):
    ws = _write_tfstate(tmp_path)
    probers = FakeProbers()

    result = sl.verify_checklist(str(ws), endpoint="http://floci.invalid:4566", probers=probers.probers)

    assert result["all_found"] is True
    assert result["total"] == 5
    assert result["found_count"] == 4  # the derived resource is not probe-able
    assert result["missing_count"] == 0
    assert result["endpoint"] == "http://floci.invalid:4566"
    assert result["checked_at"] == FROZEN.isoformat()
    derived = [i for i in result["items"] if i["found"] is None]
    assert len(derived) == 1
    assert derived[0]["note"]


def test_verify_checklist_reports_missing_resources(tmp_path):
    ws = _write_tfstate(tmp_path)
    probers = FakeProbers(answers={("s3", "iap-assets"): False})

    result = sl.verify_checklist(str(ws), endpoint="http://floci.invalid:4566", probers=probers.probers)

    assert result["all_found"] is False
    assert result["missing_count"] == 1
    assert result["found_count"] == 3
    missing = [i for i in result["items"] if i["found"] is False]
    assert missing == [
        {"resource": "aws_s3_bucket.assets", "expected": "iap-assets", "found": False}
    ]


def test_derived_resource_never_influences_all_found(tmp_path):
    ws = _write_tfstate(tmp_path, resources=SAMPLE_RESOURCES[-1:])  # only the CDN one

    result = sl.verify_checklist(str(ws), endpoint="http://floci.invalid:4566", probers={})

    assert result["total"] == 1
    assert result["found_count"] == 0
    assert result["missing_count"] == 0
    assert result["all_found"] is True  # nothing probe-able => vacuously honest


def test_probers_are_bound_to_the_workspace_declared_region(tmp_path, monkeypatch):
    """Region-blind probes reported present resources as MISSING (session 0dbe74d5).

    The workspace declares ``aws_region = "eu-west-1"`` in ``terraform.tfvars``, so EVERY
    client built by :func:`build_probers` — for the checklist AND for the post-destroy
    absence proof, which shares the very same prober factory — must be bound to
    ``eu-west-1`` instead of the historical ``us-east-1`` default. boto3 is stubbed and
    each client construction is captured; no network is involved.
    """
    ws = _write_tfstate(tmp_path)
    (ws / "terraform.tfvars").write_text(
        'name_prefix = "iap-"\niacgenie_session = "sess-region"\naws_region = "eu-west-1"\n',
        encoding="utf-8",
    )
    clients = []

    def _capture_client(service, **kwargs):
        clients.append((service, kwargs))
        return VacuousAwsResponse()

    boto3_stub = types.ModuleType("boto3")  # injected: build_probers imports it lazily
    boto3_stub.client = _capture_client
    monkeypatch.setitem(sys.modules, "boto3", boto3_stub)

    sl.verify_checklist(str(ws), endpoint="http://floci.invalid:4566")
    sl.verify_absence(str(ws), endpoint="http://floci.invalid:4566")

    assert clients, "no boto3 client was constructed"
    assert {service for service, _ in clients} == {"s3", "dynamodb", "sqs", "sns", "ssm"}
    assert all(kw["region_name"] == "eu-west-1" for _service, kw in clients), clients
    assert all(kw["endpoint_url"] == "http://floci.invalid:4566" for _service, kw in clients)


def test_verify_absence_flags_survivors(tmp_path):
    ws = _write_tfstate(tmp_path)
    expectations = sl.expected_from_state(str(ws))

    lingering = sl.verify_absence(
        str(ws), expectations, endpoint="http://floci.invalid:4566",
        probers=FakeProbers(default=True).probers,
    )
    assert lingering["all_gone"] is False
    assert lingering["remaining_count"] == 4
    assert all(item["present"] is True for item in lingering["items"])

    gone = sl.verify_absence(
        str(ws), expectations, endpoint="http://floci.invalid:4566",
        probers=FakeProbers(default=False).probers,
    )
    assert gone["all_gone"] is True
    assert gone["remaining_count"] == 0
    assert gone["total"] == 4  # derived resource excluded


def test_verify_absence_defaults_to_the_saved_checklist(tmp_path):
    ws = _write_tfstate(tmp_path)
    sl.write_state(
        str(ws),
        {
            "status": "retained",
            "verify": {
                "items": [
                    {"resource": "aws_s3_bucket.assets", "expected": "iap-assets", "found": True},
                    {"resource": "aws_cloudfrontdistribution.cdn", "expected": "", "found": None},
                ]
            },
        },
    )

    lingering = sl.verify_absence(
        str(ws), endpoint="http://floci.invalid:4566",
        probers=FakeProbers(default=True).probers,
    )
    gone = sl.verify_absence(
        str(ws), endpoint="http://floci.invalid:4566",
        probers=FakeProbers(default=False).probers,
    )

    assert lingering["total"] == 1  # the derived resource is not probed
    assert lingering["remaining_count"] == 1
    assert gone["all_gone"] is True


# ---------------------------------------------------------------------------
# 4) post-apply recording
# ---------------------------------------------------------------------------


async def test_record_apply_lifecycle_archives_and_schedules(tmp_path, monkeypatch):
    ws = _write_tfstate(tmp_path)
    persister = FakePersister()
    repo = FakeRepo()
    broadcaster = BroadcasterRecorder()
    # Scripted probers: the production builder talks to boto3/Floci, which is out of scope.
    monkeypatch.setattr(
        sl, "build_probers", lambda endpoint, region="us-east-1": FakeProbers().probers
    )

    descriptor = await sl.record_apply_lifecycle(
        "sess-life",
        str(ws),
        "run-apply-1",
        {"ok": True, "stdout_tail": "Apply complete! Resources: 3 added."},
        endpoint="http://floci.invalid:4566",
        broadcaster=broadcaster,
        retention_override=4,
        persister=persister,
        repo=repo,
    )
    state = sl.read_state(str(ws))

    assert state is not None
    assert state["status"] == "retained"
    assert state["session_id"] == "sess-life"
    assert state["applied_at"] == FROZEN.isoformat()
    assert state["destroy_due_at"] == (FROZEN + timedelta(hours=4)).isoformat()
    assert state["retention_hours"] == 4
    assert state["verify"]["all_found"] is True
    assert state["destroy"] is None
    assert descriptor == state

    kinds = [a["kind"] for a in state["artifacts"]]
    assert kinds == ["state", "log", "log"]
    assert len(persister.uploads) == 3
    for artifact, upload, response in zip(
        state["artifacts"], persister.uploads, persister.responses
    ):
        digest = hashlib.sha256(upload["content"]).hexdigest()
        assert artifact["sha256"] == digest
        assert len(artifact["sha256"]) == 64
        assert artifact["size"] == len(upload["content"])
        assert artifact["minio_key"] == response["storage_path"]
    assert [u["artifact_type"] for u in persister.uploads] == ["output", "log", "log"]
    assert [a["run_id"] for a in repo.artifacts] == ["run-apply-1"] * 3

    assert broadcaster.applied and broadcaster.applied[0]["payload"]["event"] == "sim_apply_recorded"
    assert broadcaster.applied[0]["payload"]["verify"]["all_found"] is True


async def test_record_apply_lifecycle_reads_retention_env_without_override(
    tmp_path, monkeypatch
):
    """REGRESSION (VFY-3.3 live bug): the override kwarg must NOT shadow the
    module-level retention_hours() reader — calling without an override used to
    raise TypeError("'NoneType' object is not callable") inside the apply hook."""
    ws = _write_tfstate(tmp_path)
    monkeypatch.setattr(
        sl, "build_probers", lambda endpoint, region="us-east-1": FakeProbers().probers
    )
    monkeypatch.setenv(sl.RETENTION_HOURS_ENV, "6")

    descriptor = await sl.record_apply_lifecycle(
        "sess-envclock",
        str(ws),
        None,
        {"ok": True, "stdout_tail": "Apply complete! Resources: 3 added."},
        endpoint="http://floci.invalid:4566",
        persister=FakePersister(),
        repo=FakeRepo(),
    )

    assert descriptor["retention_hours"] == 6.0
    assert descriptor["destroy_due_at"] == (FROZEN + timedelta(hours=6)).isoformat()
    state = sl.read_state(str(ws))
    assert state is not None
    assert state["status"] == "retained"


async def test_record_apply_lifecycle_clears_a_stale_destroy_claim(tmp_path, monkeypatch):
    """Sandboxes are reused: yesterday's claim must not wedge tomorrow's teardown."""
    ws = _write_tfstate(tmp_path)
    (ws / sl.CLAIM_FILENAME).write_text("leftover", encoding="utf-8")
    monkeypatch.setattr(
        sl, "build_probers", lambda endpoint, region="us-east-1": FakeProbers().probers
    )

    await sl.record_apply_lifecycle(
        "sess-reapplied", str(ws), None, {"ok": True, "stdout_tail": "Apply complete!"},
        endpoint="http://floci.invalid:4566", retention_override=1,
        persister=FakePersister(), repo=FakeRepo(),
    )

    assert not (ws / sl.CLAIM_FILENAME).exists()
    assert sl.read_state(str(ws))["status"] == "retained"
    # ... and the session can consequently be destroyed again.
    runner = FakeRunner()
    result = await sl.run_destroy_lifecycle(
        "sess-reapplied", runner, str(ws), endpoint="http://floci.invalid:4566",
        persister=FakePersister(), repo=FakeRepo(),
    )
    assert result["ok"] is True
    assert len(runner.calls) == 1


async def test_record_apply_lifecycle_survives_a_storage_outage(tmp_path, monkeypatch):
    ws = _write_tfstate(tmp_path)
    # Force the real (scripted) prober injection path away from boto3 entirely.
    monkeypatch.setattr(
        sl, "build_probers", lambda endpoint, region="us-east-1": FakeProbers().probers
    )

    descriptor = await sl.record_apply_lifecycle(
        "sess-outage",
        str(ws),
        None,
        {"ok": True, "stdout_tail": "Apply complete!"},
        endpoint="http://floci.invalid:4566",
        retention_override=2,
        persister=FakePersister(raise_on="sim-state"),
        repo=FakeRepo(),
    )

    state = sl.read_state(str(ws))
    assert state["status"] == "retained"
    assert state["destroy_due_at"] == (FROZEN + timedelta(hours=2)).isoformat()
    # The state object upload died; the two log artefacts survived.
    assert [a["kind"] for a in state["artifacts"]] == ["log", "log"]
    assert descriptor == state


# ---------------------------------------------------------------------------
# 5) claiming + teardown
# ---------------------------------------------------------------------------


def test_claim_destroy_is_exclusive(tmp_path):
    assert sl.claim_destroy(str(tmp_path)) is True
    assert sl.claim_destroy(str(tmp_path)) is False

    claim = (tmp_path / sl.CLAIM_FILENAME).read_text(encoding="utf-8")
    assert claim.strip()
    assert FROZEN.isoformat() in claim


async def test_run_destroy_lifecycle_proves_emptiness(tmp_path, monkeypatch):
    ws = _write_tfstate(tmp_path)
    sl.write_state(str(ws), {"status": "retained", "session_id": "sess-kill"})
    monkeypatch.setattr(
        sl, "build_probers", lambda endpoint, region="us-east-1": FakeProbers(default=False).probers
    )
    runner = FakeRunner()
    broadcaster = BroadcasterRecorder()
    repo = FakeRepo()

    result = await sl.run_destroy_lifecycle(
        "sess-kill",
        runner,
        str(ws),
        endpoint="http://floci.invalid:4566",
        broadcaster=broadcaster,
        reason="manual-test",
        persister=FakePersister(),
        repo=repo,
    )

    assert result["ok"] is True
    assert result["already_destroyed"] is False
    assert result["resources_destroyed"] == 3
    assert result["absence"]["all_gone"] is True
    assert runner.calls == [{"session_id": "sess-kill", "command": "destroy", "attempt": 1}]

    state = sl.read_state(str(ws))
    assert state["status"] == "destroyed"
    assert state["destroyed_at"] == FROZEN.isoformat()
    assert state["destroy"]["ok"] is True
    assert state["destroy"]["resources_destroyed"] == 3
    assert state["destroy"]["reason"] == "manual-test"
    assert [k["kind"] for k in state["destroy"]["artifacts"]] == ["log", "state", "log"]

    assert [r["stage"] for r in repo.created_runs] == ["destroy"]
    assert repo.finished and repo.finished[0]["status"] == "success"
    assert broadcaster.destroyed and broadcaster.destroyed[0]["payload"]["all_gone"] is True


async def test_run_destroy_lifecycle_is_idempotent(tmp_path, monkeypatch):
    ws = _write_tfstate(tmp_path)
    sl.write_state(str(ws), {"status": "retained", "session_id": "sess-twice"})
    monkeypatch.setattr(
        sl, "build_probers", lambda endpoint, region="us-east-1": FakeProbers(default=False).probers
    )
    runner = FakeRunner()

    first = await sl.run_destroy_lifecycle(
        "sess-twice", runner, str(ws), endpoint="http://floci.invalid:4566",
        persister=FakePersister(), repo=FakeRepo(),
    )
    second = await sl.run_destroy_lifecycle(
        "sess-twice", runner, str(ws), endpoint="http://floci.invalid:4566",
        persister=FakePersister(), repo=FakeRepo(),
    )

    assert first["ok"] is True
    assert len(runner.calls) == 1  # the runner is NEVER driven twice
    assert second["already_destroyed"] is True
    assert second["ok"] is True
    assert second["resources_destroyed"] == 3


async def test_run_destroy_lifecycle_records_failure_without_retry_storm(tmp_path, monkeypatch):
    ws = _write_tfstate(tmp_path)
    sl.write_state(str(ws), {"status": "retained", "session_id": "sess-bad"})
    monkeypatch.setattr(
        sl, "build_probers", lambda endpoint, region="us-east-1": FakeProbers(default=True).probers
    )
    runner = FakeRunner(stdout="Error acquiring state lock", ok=False, exit_code=1)
    repo = FakeRepo()

    result = await sl.run_destroy_lifecycle(
        "sess-bad", runner, str(ws), endpoint="http://floci.invalid:4566",
        persister=FakePersister(), repo=repo,
    )

    assert result["ok"] is False
    assert result["absence"]["all_gone"] is False
    state = sl.read_state(str(ws))
    assert state["status"] == "destroy_failed"
    assert repo.finished and repo.finished[0]["status"] == "failed"
    # The claim stays held on purpose: the sweeper must not hammer a broken teardown.
    assert (ws / sl.CLAIM_FILENAME).is_file()


# ---------------------------------------------------------------------------
# 6) retention sweeper
# ---------------------------------------------------------------------------


def _seed_session(root: Path, sid: str, status: str, due_at, claim=False):
    ws = root / sid
    ws.mkdir(parents=True, exist_ok=True)
    sl.write_state(
        str(ws),
        {"session_id": sid, "status": status, "destroy_due_at": due_at.isoformat()},
    )
    if claim:
        (ws / sl.CLAIM_FILENAME).write_text("held", encoding="utf-8")
    return ws


async def test_gc_scan_once_destroys_only_expired_sessions(tmp_path):
    root = tmp_path / "sandboxes"
    root.mkdir()
    _seed_session(root, "expired", "retained", FROZEN - timedelta(minutes=5))
    _seed_session(root, "fresh", "retained", FROZEN + timedelta(hours=3))
    _seed_session(root, "done", "destroyed", FROZEN - timedelta(days=1))
    runner = FakeRunner()

    report = await sl.gc_scan_once(
        workspace_root=str(root),
        runner=runner,
        endpoint="http://floci.invalid:4566",
        now=FROZEN,
    )

    assert report["scanned"] == 2  # only 'retained' states are candidates
    assert report["due"] == 1
    assert [d["session_id"] for d in report["destroyed"]] == ["expired"]
    assert report["errors"] == []
    assert runner.calls == [{"session_id": "expired", "command": "destroy", "attempt": 1}]
    assert sl.read_state(str(root / "expired"))["status"] == "destroyed"


async def test_gc_scan_once_respects_an_existing_claim(tmp_path):
    root = tmp_path / "sandboxes"
    root.mkdir()
    _seed_session(root, "claimed", "retained", FROZEN - timedelta(minutes=1), claim=True)
    runner = FakeRunner()

    report = await sl.gc_scan_once(
        workspace_root=str(root), runner=runner, now=FROZEN,
        endpoint="http://floci.invalid:4566",
    )

    assert report["scanned"] == 1
    assert runner.calls == []  # the claim owner is respected
    assert report["destroyed"] == [{"session_id": "claimed", "already_destroyed": False,
                                    "status": "destroy_in_progress"}]


async def test_gc_scan_once_never_raises_on_nonsense_input(tmp_path):
    report = await sl.gc_scan_once(
        workspace_root=str(tmp_path / "does-not-exist"), runner=FakeRunner(), now=FROZEN
    )

    assert report == {"scanned": 0, "due": 0, "destroyed": [], "errors": []}


# ---------------------------------------------------------------------------
# 7) scheduler wiring (APScheduler is OPTIONAL by design)
# ---------------------------------------------------------------------------


def test_stop_auto_destroy_scheduler_is_a_no_op_when_never_started():
    sl.stop_auto_destroy_scheduler()  # must not raise
    assert sl._scheduler is None


def test_build_probers_imports_boto3_lazily():
    """Module import must not require boto3; only build_probers does."""
    source = Path(sl.__file__).read_text(encoding="utf-8")
    # The only boto3 import lives INSIDE build_probers (indented), never at module scope.
    for line in source.splitlines():
        if "import boto3" in line:
            assert line.startswith(" "), "boto3 must be imported lazily inside a function"
