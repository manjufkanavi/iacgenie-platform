# SPDX-License-Identifier: MPL-2.0
"""F7.6 G4 sandbox apply + smoke gate — hermetic unit tests (no docker, no network, no DB).

Mirrors ``tests/unit/test_gates_g3.py``: a scripted fake :class:`TofuRunner`
stands in for the real executor, injected probers stand in for the boto3
smoke probes, and ``services.sim_lifecycle.verify_absence`` is patched so the
emptiness proof never touches a socket. Every verdict path — PASS / WARN /
FAIL / SKIP / ERROR — is exercised deterministically, and the router is tested
through a minimal FastAPI app with auth overridden.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_gates_g4.py -q
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.gates as gates_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import sim_lifecycle as sl  # noqa: E402
from services.gates import result_store  # noqa: E402
from services.gates import sandbox_g4 as sg4  # noqa: E402
from services.gates.models import GateReport, Reason, Verdict  # noqa: E402

USER = {"uid": "uid-dev", "email": "dev@example.com", "role": "developer"}

# ---------------------------------------------------------------------------
# Fixture stacks
# ---------------------------------------------------------------------------

SUPPORTED_STACK = """
provider "aws" {
  region = "us-east-1"
}

resource "aws_s3_bucket" "demo" {
  bucket = "iacgenie-demo-bucket"
}

resource "aws_dynamodb_table" "demo" {
  name         = "iacgenie-demo-table"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"
  attribute {
    name = "id"
    type = "S"
  }
}

resource "aws_sqs_queue" "demo" {
  name = "iacgenie-demo-queue"
}
"""

UNSUPPORTED_STACK = """
provider "aws" {
  region = "us-east-1"
}

resource "aws_iam_role" "oops" {
  name = "iacgenie-oops-role"
}
"""

MIXED_STACK = SUPPORTED_STACK + """
resource "aws_iam_role" "extra" {
  name = "iacgenie-extra-role"
}
"""

#: What the fake runner "creates" — parsed by sim_lifecycle.expected_from_state.
TFSTATE = {
    "version": 4,
    "resources": [
        {"type": "aws_s3_bucket", "name": "demo", "instances": [{"attributes": {"bucket": "iacgenie-demo-bucket"}}]},
        {"type": "aws_dynamodb_table", "name": "demo", "instances": [{"attributes": {"name": "iacgenie-demo-table"}}]},
        {"type": "aws_sqs_queue", "name": "demo", "instances": [{"attributes": {"name": "iacgenie-demo-queue"}}]},
    ],
}


# ---------------------------------------------------------------------------
# Fakes: runner, persister, repo, probers, adapter
# ---------------------------------------------------------------------------


def _ok(stage: str) -> SimpleNamespace:
    return SimpleNamespace(ok=True, exit_code=0, duration_ms=5, stdout_tail=f"{stage} complete", stderr_tail="")


class FakeRunner:
    """Scripted stand-in for :class:`~services.tofu_runner.TofuRunner`.

    Scripts outcomes per command; a callable handler receives
    ``(session_id, command, ws_dir)`` and may mutate the fake (writing
    tfstate, flipping the emulator-alive flag). Unscripted commands fall back
    to sane defaults: init/validate succeed, apply writes the state fixture,
    destroy empties the emulator.
    """

    def __init__(self, root: Path, script=None):
        self.workspace_root = str(root)
        self.commands = []
        self.script = dict(script or {})
        self.emulator = {"alive": False}

    # -- default handlers ----------------------------------------------------
    def _default_apply(self, session_id, command, ws):
        (ws / "terraform.tfstate").write_text(json.dumps(TFSTATE), encoding="utf-8")
        self.emulator["alive"] = True
        return SimpleNamespace(ok=True, exit_code=0, duration_ms=7, stdout_tail="Apply complete! Resources: 3 added.", stderr_tail="")

    def _default_destroy(self, session_id, command, ws):
        self.emulator["alive"] = False
        return SimpleNamespace(ok=True, exit_code=0, duration_ms=6, stdout_tail="Destroy complete! Resources:  3 destroyed.", stderr_tail="")

    def _handler_for(self, command):
        if command in self.script:
            return self.script[command]
        if command == "apply":
            return self._default_apply
        if command == "destroy":
            return self._default_destroy
        return None

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.commands.append(command)
        ws = Path(self.workspace_root) / session_id
        handler = self._handler_for(command)
        if handler is None:
            return _ok(command)
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            return handler(session_id, command, ws)
        return handler


class FakePersister:
    def __init__(self):
        self.uploads = []

    async def upload_artifact(self, **kwargs):
        self.uploads.append(kwargs.get("filename"))
        return {"storage_path": f"sim-bucket/{kwargs.get('filename')}"}


class FakeRepo:
    def __init__(self):
        self.finished = []

    def add_artifact(self, *args, **kwargs):
        pass

    def create_run(self, *args, **kwargs):
        return {"id": "run-g4-test"}

    def finish_run(self, *args, **kwargs):
        self.finished.append(args)


class FakeAdapter:
    """Captures SQL; optionally explodes like a missing table would."""

    def __init__(self, fail=None, rows=None):
        self.calls = []
        self.fail = fail
        self.rows = rows or []

    def execute_command(self, sql, params):
        self.calls.append(("command", sql, params))
        if self.fail:
            raise self.fail
        return None

    def execute_query(self, sql, params):
        self.calls.append(("query", sql, params))
        if self.fail:
            raise self.fail
        return self.rows


def make_probers(runner: FakeRunner, *, missing=()):
    """Probe callables consulting the fake emulator's alive-flag."""

    def probe(_name):
        return runner.emulator["alive"]

    out = {kind: probe for kind in ("s3", "dynamodb", "sqs", "sns", "ssm")}
    for kind in missing:
        out[kind] = lambda _name: False
    return out


def make_ws(tmp_path: Path, text: str = SUPPORTED_STACK) -> Path:
    ws = tmp_path / "candidate"
    ws.mkdir(exist_ok=True)
    (ws / "main.tf").write_text(text, encoding="utf-8")
    return ws


@pytest.fixture(autouse=True)
def sim_env(monkeypatch):
    """Simulation ON + hermetic absence proof (no boto3, no sockets)."""
    monkeypatch.setenv("IACGENIE_SIM_ENABLED", "true")
    monkeypatch.setenv("FLOCI_ENDPOINT", "http://floci.invalid:4566")
    monkeypatch.setattr(
        sl,
        "verify_absence",
        lambda *a, **k: {
            "checked_at": "test",
            "endpoint": None,
            "items": [],
            "total": 0,
            "remaining_count": 0,
            "all_gone": True,
        },
    )


def run_gate(tmp_path, runner, *, diff=None, probers=None, **kwargs):
    """One convenient entry: run_g4 with archival disabled-by-default fakes."""
    import asyncio

    persister = kwargs.pop("persister", FakePersister())
    repo = kwargs.pop("repo", FakeRepo())
    return asyncio.run(
        sg4.run_g4(
            tmp_path,
            diff=diff,
            runner=runner,
            endpoint="http://floci.invalid:4566",
            probers=probers if probers is not None else make_probers(runner),
            persister=persister,
            repo=repo,
            **kwargs,
        )
    )


# ---------------------------------------------------------------------------
# Admission paths: SKIP before any compute
# ---------------------------------------------------------------------------


def test_missing_workspace_raises(tmp_path):
    import asyncio

    with pytest.raises(Exception):
        asyncio.run(sg4.run_g4(tmp_path / "nope", runner=FakeRunner(tmp_path / "sb")))


def test_no_tofu_artefacts_skips(tmp_path):
    import asyncio

    ws = tmp_path / "candidate"
    ws.mkdir()
    (ws / "notes.txt").write_text("nothing here", encoding="utf-8")
    report = asyncio.run(
        sg4.run_g4(ws, runner=FakeRunner(tmp_path / "sb"), endpoint="http://floci.invalid:4566", probers={}, persister=None, repo=None)
    )
    assert report.verdict is Verdict.SKIP
    assert report.checks[0].reasons[0].code == sg4.CODE_NO_ARTEFACTS


def test_sim_disabled_skips(tmp_path, monkeypatch):
    monkeypatch.delenv("IACGENIE_SIM_ENABLED", raising=False)
    ws = make_ws(tmp_path)
    runner = FakeRunner(tmp_path / "sb")
    report = run_gate(ws, runner)
    assert report.verdict is Verdict.SKIP
    assert report.checks[0].reasons[0].code == sg4.CODE_SIM_DISABLED
    assert runner.commands == []  # no compute burned


def test_plan_only_profile_skips_without_applying(tmp_path):
    ws = make_ws(tmp_path, UNSUPPORTED_STACK)
    runner = FakeRunner(tmp_path / "sb")
    report = run_gate(ws, runner)
    assert report.verdict is Verdict.SKIP
    assert report.checks[0].reasons[0].code == sg4.CODE_PROFILE_PLAN_ONLY
    assert runner.commands == []  # applying a non-emulatable stack would be theatre
    assert report.meta["sandbox_removed"] is True


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_happy_path_passes_end_to_end(tmp_path):
    ws = make_ws(tmp_path)
    runner = FakeRunner(tmp_path / "sb")
    persister, repo = FakePersister(), FakeRepo()
    report = run_gate(ws, runner, persister=persister, repo=repo)

    assert report.verdict is Verdict.PASS
    by_check = {check.check: check.verdict for check in report.checks}
    assert by_check == {
        sg4.CHECK_PREPARE: Verdict.PASS,
        sg4.CHECK_INIT: Verdict.PASS,
        sg4.CHECK_VALIDATE: Verdict.PASS,  # transform profile ⇒ validate runs
        sg4.CHECK_APPLY: Verdict.PASS,
        sg4.CHECK_SMOKE: Verdict.PASS,
        sg4.CHECK_TEARDOWN: Verdict.PASS,
    }
    assert runner.commands == ["init", "validate", "apply", "destroy"]
    assert report.meta["profile"] == "transform"
    assert report.meta["sandbox_removed"] is True
    assert report.meta["teardown"]["all_gone"] is True
    # the sandbox directory itself is gone after a proved teardown
    assert not (Path(runner.workspace_root) / report.meta["session_id"]).exists()
    # smoke saw all three probeable resources
    smoke = next(c for c in report.checks if c.check == sg4.CHECK_SMOKE)
    assert smoke.meta["smoke"]["found_count"] == 3
    assert smoke.meta["smoke"]["all_found"] is True
    # evidence was archived (state + apply log + checklist at record time;
    # the destroy phase archives its own post-mortem trio on the same persister)
    assert report.meta["evidence"]["artifacts"] == 3
    assert len(persister.uploads) >= 3


def test_diff_application_recorded(tmp_path, monkeypatch):
    calls = {}

    def fake_apply_patch(launcher, *, image, diff):
        calls["diff"] = diff
        return "git", ""

    monkeypatch.setattr(sg4, "_apply_patch", fake_apply_patch)
    ws = make_ws(tmp_path)
    runner = FakeRunner(tmp_path / "sb")
    report = run_gate(ws, runner, diff="--- a/main.tf\n+++ b/main.tf\n@@ -1 +1 @@\n-x\n+y\n")
    assert report.verdict is Verdict.PASS
    assert calls["diff"].startswith("--- a/main.tf")
    prepare = next(c for c in report.checks if c.check == sg4.CHECK_PREPARE)
    assert prepare.meta["patch"] == {"applied": True, "mechanism": "git"}


def test_patch_failure_fails_and_removes_sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(sg4, "_apply_patch", lambda launcher, *, image, diff: (None, "hunk refused"))
    ws = make_ws(tmp_path)
    runner = FakeRunner(tmp_path / "sb")
    report = run_gate(ws, runner, diff="garbage")
    assert report.verdict is Verdict.FAIL
    prepare = next(c for c in report.checks if c.check == sg4.CHECK_PREPARE)
    assert prepare.reasons[0].code == sg4.CODE_PATCH_FAILED
    assert runner.commands == []  # nothing applied
    assert report.meta["sandbox_removed"] is True


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------


def test_apply_failure_fails_but_still_tears_down(tmp_path):
    ws = make_ws(tmp_path)
    runner = FakeRunner(
        tmp_path / "sb",
        script={"apply": SimpleNamespace(ok=False, exit_code=1, duration_ms=3, stdout_tail="Error: nope", stderr_tail="")},
    )
    report = run_gate(ws, runner)
    assert report.verdict is Verdict.FAIL
    by_check = {check.check: check.verdict for check in report.checks}
    assert by_check[sg4.CHECK_APPLY] is Verdict.FAIL
    assert by_check[sg4.CHECK_SMOKE] is Verdict.SKIP  # upstream blocked
    assert by_check[sg4.CHECK_TEARDOWN] is Verdict.PASS  # destroy still ran
    assert "destroy" in runner.commands
    apply_check = next(c for c in report.checks if c.check == sg4.CHECK_APPLY)
    assert apply_check.reasons[0].code == sg4.CODE_APPLY_FAILED


def test_apply_exception_is_error_never_pass(tmp_path):
    ws = make_ws(tmp_path)
    runner = FakeRunner(tmp_path / "sb", script={"apply": RuntimeError("sidecar exploded")})
    report = run_gate(ws, runner)
    assert report.verdict is Verdict.ERROR
    apply_check = next(c for c in report.checks if c.check == sg4.CHECK_APPLY)
    assert apply_check.reasons[0].code == sg4.CODE_APPLY_ENVIRONMENTAL


def test_init_failure_blocks_apply(tmp_path):
    ws = make_ws(tmp_path)
    runner = FakeRunner(
        tmp_path / "sb",
        script={"init": SimpleNamespace(ok=False, exit_code=1, duration_ms=2, stdout_tail="", stderr_tail="provider missing")},
    )
    report = run_gate(ws, runner)
    assert report.verdict is Verdict.FAIL
    assert "apply" not in runner.commands
    init_check = next(c for c in report.checks if c.check == sg4.CHECK_INIT)
    assert init_check.reasons[0].code == sg4.CODE_INIT_FAILED
    teardown = next(c for c in report.checks if c.check == sg4.CHECK_TEARDOWN)
    assert teardown.verdict is Verdict.SKIP  # nothing reached the emulator
    assert teardown.reasons[0].code == sg4.CODE_TEARDOWN_NOT_NEEDED


def test_transform_that_fails_validation_is_refused(tmp_path):
    ws = make_ws(tmp_path, MIXED_STACK)
    runner = FakeRunner(
        tmp_path / "sb",
        script={"validate": SimpleNamespace(ok=False, exit_code=1, duration_ms=2, stdout_tail="", stderr_tail="rewrite broke the stack")},
    )
    report = run_gate(ws, runner)
    assert report.verdict is Verdict.FAIL
    validate_check = next(c for c in report.checks if c.check == sg4.CHECK_VALIDATE)
    assert validate_check.reasons[0].code == sg4.CODE_TRANSFORM_INVALID
    assert "apply" not in runner.commands


def test_smoke_miss_fails_the_gate(tmp_path):
    ws = make_ws(tmp_path)
    runner = FakeRunner(tmp_path / "sb")
    report = run_gate(ws, runner, probers=make_probers(runner, missing=("s3",)))
    assert report.verdict is Verdict.FAIL
    smoke = next(c for c in report.checks if c.check == sg4.CHECK_SMOKE)
    assert smoke.verdict is Verdict.FAIL
    assert smoke.reasons[0].code == sg4.CODE_SMOKE_MISSING
    assert "aws_s3_bucket.demo" in smoke.reasons[0].message


def test_broken_probe_pass_is_error(tmp_path):
    ws = make_ws(tmp_path)
    runner = FakeRunner(tmp_path / "sb")

    def raiser(_name):
        raise ConnectionResetError("emulator socket died")

    probers = make_probers(runner)
    probers["s3"] = raiser
    report = run_gate(ws, runner, probers=probers)
    assert report.verdict is Verdict.ERROR
    smoke = next(c for c in report.checks if c.check == sg4.CHECK_SMOKE)
    assert smoke.reasons[0].code == sg4.CODE_SMOKE_ERROR


def test_failed_teardown_warns_and_retains_sandbox(tmp_path):
    ws = make_ws(tmp_path)
    runner = FakeRunner(
        tmp_path / "sb",
        script={"destroy": SimpleNamespace(ok=False, exit_code=1, duration_ms=2, stdout_tail="", stderr_tail="destroy refused")},
    )
    report = run_gate(ws, runner)
    assert report.verdict is Verdict.WARN  # apply+smoke passed; teardown disclosed
    teardown = next(c for c in report.checks if c.check == sg4.CHECK_TEARDOWN)
    assert teardown.reasons[0].code == sg4.CODE_TEARDOWN_FAILED
    assert report.meta["sandbox_removed"] is False
    assert (Path(runner.workspace_root) / report.meta["session_id"]).is_dir()


def test_residual_resources_warn(tmp_path, monkeypatch):
    ws = make_ws(tmp_path)
    runner = FakeRunner(tmp_path / "sb")
    monkeypatch.setattr(
        sl,
        "verify_absence",
        lambda *a, **k: {
            "checked_at": "test", "endpoint": None, "items": [], "total": 1,
            "remaining_count": 1, "all_gone": False,
        },
    )
    report = run_gate(ws, runner)
    assert report.verdict is Verdict.WARN
    teardown = next(c for c in report.checks if c.check == sg4.CHECK_TEARDOWN)
    assert teardown.reasons[0].code == sg4.CODE_TEARDOWN_RESIDUAL
    assert report.meta["sandbox_removed"] is False


def test_internal_crash_is_error(tmp_path, monkeypatch):
    monkeypatch.setattr(sg4, "_clone_into", lambda src, dst: (_ for _ in ()).throw(OSError("disk on fire")))
    ws = make_ws(tmp_path)
    report = run_gate(ws, FakeRunner(tmp_path / "sb"))
    assert report.verdict is Verdict.ERROR
    assert report.checks[0].reasons[0].code == sg4.CODE_INTERNAL


def test_sync_facade_returns_report(tmp_path, monkeypatch):
    monkeypatch.delenv("IACGENIE_SIM_ENABLED", raising=False)
    ws = make_ws(tmp_path)
    report = sg4.run_g4_sync(ws, runner=FakeRunner(tmp_path / "sb"), endpoint="http://floci.invalid:4566", probers={}, persister=None, repo=None)
    assert isinstance(report, GateReport)
    assert report.verdict is Verdict.SKIP


# ---------------------------------------------------------------------------
# Proposal attachment (result_store)
# ---------------------------------------------------------------------------


def _sample_report() -> GateReport:
    return GateReport(
        gate="g4",
        verdict=Verdict.PASS,
        checks=[
            sg4.CheckResult(
                gate="g4", check="smoke_verify", tool="floci-probes", verdict=Verdict.PASS,
                reasons=[Reason("g4_smoke_all_found", "All 3 probeable resource(s) verified")],
            )
        ],
        started_at="t0",
        finished_at="t1",
        meta={"session_id": "g4-x"},
    )


def test_attach_writes_row():
    import asyncio

    adapter = FakeAdapter()
    descriptor = asyncio.run(result_store.attach_gate_report(_sample_report(), proposal_id="prop-1", adapter=adapter))
    assert descriptor["attached"] is True
    assert descriptor["result_id"]
    # F7.10: a successful attach now follows with a BEST-EFFORT autonomy-engine
    # probe (one extra SELECT against remediation_proposals); the gate write
    # itself remains the first call and the descriptor discloses the probe.
    inserts = [call for call in adapter.calls if "INSERT INTO gate_results" in call[1]]
    assert len(inserts) == 1
    sql = inserts[0][1]
    params = inserts[0][2]
    assert params["proposal_id"] == "prop-1"
    assert params["gate"] == "g4"
    assert params["verdict"] == "pass"
    assert json.loads(params["reasons_json"])[0]["code"] == "g4_smoke_all_found"
    assert descriptor["auto_approval"]["auto_approved"] is False


def test_attach_without_proposal_discloses():
    import asyncio

    descriptor = asyncio.run(result_store.attach_gate_report(_sample_report(), proposal_id=None, adapter=FakeAdapter()))
    assert descriptor["attached"] is False
    assert "no proposal_id" in descriptor["reason"]


def test_attach_missing_table_degrades_with_hint():
    import asyncio

    adapter = FakeAdapter(fail=RuntimeError('relation "gate_results" does not exist'))
    descriptor = asyncio.run(result_store.attach_gate_report(_sample_report(), proposal_id="prop-1", adapter=adapter))
    assert descriptor["attached"] is False
    assert "027" in descriptor["reason"]


def test_fetch_parses_rows():
    import asyncio

    rows = [{
        "id": "r1", "proposal_id": "prop-1", "gate": "g4", "verdict": "pass",
        "reasons_json": '[{"code": "g4_applied"}]', "report_json": '{"gate": "g4"}',
        "ran_at": None,
    }]
    out = asyncio.run(result_store.fetch_gate_results("prop-1", adapter=FakeAdapter(rows=rows)))
    assert out[0]["reasons"][0]["code"] == "g4_applied"
    assert out[0]["report"]["gate"] == "g4"


# ---------------------------------------------------------------------------
# Router surface
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("IACGENIE_GATE_WORKSPACE_ROOTS", str(tmp_path))
    app = FastAPI()
    app.include_router(gates_router_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: USER
    return TestClient(app), tmp_path


def test_router_g4_happy_path(client, monkeypatch):
    tc, tmp_path = client
    ws = tmp_path / "candidate"
    ws.mkdir()

    async def fake_run_g4(workspace, *, diff=None, proposal_id=None, **kwargs):
        return GateReport(gate="g4", verdict=Verdict.PASS, checks=[], started_at="t", finished_at="t", meta={"session_id": "g4-fake"})

    async def fake_attach(report, *, proposal_id=None):
        return {"attached": bool(proposal_id), "proposal_id": proposal_id}

    monkeypatch.setattr(gates_router_mod, "run_g4", fake_run_g4)
    monkeypatch.setattr(gates_router_mod, "attach_gate_report", fake_attach)

    response = tc.post("/api/gates/g4", json={"workspace_path": str(ws), "proposal_id": "prop-9"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["overall_verdict"] == "pass"
    assert payload["gates"][0]["gate"] == "g4"
    assert payload["attachment"]["attached"] is True
    assert payload["requested"]["proposal_id"] == "prop-9"


def test_router_g4_escapes_are_403(client):
    tc, _tmp = client
    response = tc.post("/api/gates/g4", json={"workspace_path": "/etc"})
    assert response.status_code == 403


def test_router_g4_bad_workspace_is_422(client, monkeypatch):
    tc, tmp_path = client
    ws = tmp_path / "candidate"
    ws.mkdir()

    async def boom(workspace, **kwargs):
        raise sg4.GateInputError("workspace path is not a directory")

    monkeypatch.setattr(gates_router_mod, "run_g4", boom)
    response = tc.post("/api/gates/g4", json={"workspace_path": str(ws)})
    assert response.status_code == 422