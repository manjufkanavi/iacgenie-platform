# SPDX-License-Identifier: MPL-2.0
"""Card T5 - services.cm_stages CM stage execution (run_cm_stage + table).

No database, no docker, no container runtime: the adapter is a recording
double and ``cm_runner.run_stream`` is replaced with a fake that reports the
observed SQL ordering. The honesty walls under test:

* chef ``test`` refuses BEFORE any adapter touch (zero recorded calls);
* the queued ``cm_runs`` row precedes the stream;
* terminal rows carry only observed-exit-code-derived verdicts
  (timeout is never success; puppet exit 2 IS success for --detailed-exitcodes).
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from services import cm_runner
from services import cm_stages
from services.cm_stages import (
    CM_STAGE_ARGV,
    VALID_CM_STAGES,
    CmStageArgvRejected,
    CmStageCliUnavailable,
    CmStageRefused,
    CmStageRejected,
    run_cm_stage,
)


# ---------------------------------------------------------------------------
# Recording adapter double
# ---------------------------------------------------------------------------


class RecordingAdapter:
    """Duck-typed adapter that records EVERY statement it is handed."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str, Dict[str, Any]]] = []
        self.writes_at_stream_time: Optional[int] = None

    def _record(self, kind: str, sql: str, params: Optional[Dict[str, Any]]) -> None:
        self.calls.append((kind, " ".join(sql.split()), dict(params or {})))

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
        self._record("read", sql, params)
        return []

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
        self._record("write", sql, params)
        norm = " ".join(sql.split())
        if "INSERT INTO cm_bindings" in norm:
            # One dict row shaped like a driver mapping row (row_to_dict reads it).
            return [
                {
                    "id": params["id"],
                    "project_id": params["project_id"],
                    "name": params["name"],
                    "cm_type": params["cm_type"],
                    "inventory": params.get("inventory"),
                    "config": params.get("config"),
                    "secret_ref": None,
                    "enabled": True,
                    "repo_url": None,
                    "repo_branch": None,
                    "repo_subdir": None,
                    "inventory_mode": cm_runner.DEFAULT_INVENTORY_MODE,
                    "created_by": params.get("created_by"),
                    "created_at": None,
                    "updated_at": None,
                }
            ]
        return None

    def writes(self, fragment: str) -> List[Dict[str, Any]]:
        return [params for kind, sql, params in self.calls if kind == "write" and fragment in sql]

    def seen_writes(self) -> int:
        return sum(1 for kind, _, _ in self.calls if kind == "write")


def _finish_params(adapter: RecordingAdapter) -> Dict[str, Any]:
    rows = adapter.writes("UPDATE cm_runs SET status")
    assert rows, "no FINISH_RUN_SQL write was recorded"
    return rows[-1]


# ---------------------------------------------------------------------------
# Fake runner stream
# ---------------------------------------------------------------------------


def _fake_stream(adapter: Optional[RecordingAdapter], result: Dict[str, Any], exc: Optional[Exception] = None):
    calls: List[Dict[str, Any]] = []

    def fake(image: str, argv: List[str], cwd: Path, env: Any, timeout: int, on_line: Any) -> Dict[str, Any]:
        calls.append({"image": image, "argv": list(argv), "cwd": cwd, "timeout": timeout})
        if adapter is not None:
            adapter.writes_at_stream_time = adapter.seen_writes()
        if on_line is not None:
            on_line("stdout", "hello from the runner")
        if exc is not None:
            raise exc
        return result

    return fake, calls


# ---------------------------------------------------------------------------
# 1. The stage -> argv table itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "stage", "argv", "kind", "ok_exit_codes", "program"),
    [
        ("ansible", "syntax-check", ["ansible-playbook", "--syntax-check", "site.yml"], "verify", {0}, "ansible-playbook"),
        ("ansible", "lint", ["ansible-lint", "site.yml"], "verify", {0}, "ansible-lint"),
        ("ansible", "check", ["ansible-playbook", "--check", "--diff", "site.yml", "-i", "inventory.ini"], "verify", {0}, "ansible-playbook"),
        ("chef", "cookstyle", ["cookstyle", "."], "verify", {0}, "cookstyle"),
        ("chef", "converge", ["chef-client", "--once", "--json-attributes", "attributes.json"], "converge", {0}, "chef-client"),
        ("puppet", "validate", ["puppet", "parser", "validate", "site.pp"], "verify", {0}, "puppet"),
        ("puppet", "plan", ["bolt", "plan", "show", "--noop"], "verify", {0}, "bolt"),
        ("puppet", "apply", ["puppet", "apply", "--detailed-exitcodes", "site.pp"], "converge", {0, 2}, "puppet"),
    ],
)
def test_stage_argv_vectors_are_exact(tool, stage, argv, kind, ok_exit_codes, program):
    entry = CM_STAGE_ARGV[tool][stage]
    assert entry["argv"] == argv
    assert entry["kind"] == kind
    assert set(entry["ok_exit_codes"]) == ok_exit_codes
    assert entry["program"] == program
    assert entry["mode"] == cm_stages.CM_STAGE_MODE_CONTAINER


def test_deploy_is_a_sandbox_sentinel_and_chef_test_is_unavailable():
    deploy = CM_STAGE_ARGV["ansible"]["deploy"]
    assert deploy["mode"] == cm_stages.CM_STAGE_MODE_SANDBOX
    assert deploy["kind"] == "converge"
    chef_test = CM_STAGE_ARGV["chef"]["test"]
    assert chef_test["mode"] == cm_stages.CM_STAGE_MODE_UNAVAILABLE
    assert chef_test["program"] == "inspec"


def test_valid_stage_vocabulary_matches_catalog_ids():
    # Exact ids the frontend sends (constants/stagePipelines.ts, no backendStage
    # aliases on any CM entry today).
    assert VALID_CM_STAGES == {
        "syntax-check", "lint", "check", "deploy",
        "cookstyle", "test", "converge",
        "validate", "plan", "apply",
    }
    assert cm_stages.CM_STAGES_BY_TOOL["ansible"] == {"syntax-check", "lint", "check", "deploy"}
    assert cm_stages.CM_STAGES_BY_TOOL["chef"] == {"cookstyle", "test", "converge"}
    assert cm_stages.CM_STAGES_BY_TOOL["puppet"] == {"validate", "plan", "apply"}


def test_every_container_program_is_allowlisted_and_bundled():
    """Policy AND reality: every executable stage runs a program the pinned
    image ships (chef test excluded BY DESIGN - it is the unavailable wall)."""
    for tool, stages in CM_STAGE_ARGV.items():
        for stage, entry in stages.items():
            if entry["mode"] != cm_stages.CM_STAGE_MODE_CONTAINER:
                continue
            program = entry["program"]
            assert program in cm_runner.ARGV_ALLOWLIST[tool], (tool, stage)
            assert program in cm_runner.IMAGE_BUNDLED_PROGRAMS[tool], (tool, stage)


def test_inspec_is_absent_from_the_pinned_chef_image_by_design():
    assert "inspec" not in cm_runner.IMAGE_BUNDLED_PROGRAMS["chef"]
    assert "inspec" in cm_runner.ARGV_ALLOWLIST["chef"]  # policy allows BYO, reality does not ship


# ---------------------------------------------------------------------------
# 2. Input rejection + the chef test wall (BEFORE any DB write)
# ---------------------------------------------------------------------------


async def test_bad_tool_and_stage_are_rejected():
    adapter = RecordingAdapter()
    with pytest.raises(CmStageRejected):
        await run_cm_stage(adapter, session_id="s", project_id="p", tool="cfengine", stage="lint")
    with pytest.raises(CmStageRejected):
        await run_cm_stage(adapter, session_id="s", project_id="p", tool="ansible", stage="teleport")
    with pytest.raises(CmStageRejected):
        await run_cm_stage(adapter, session_id="s", project_id="", tool="ansible", stage="lint")
    assert adapter.calls == []


async def test_chef_test_refuses_before_any_adapter_touch():
    adapter = RecordingAdapter()
    with pytest.raises(CmStageCliUnavailable) as excinfo:
        await run_cm_stage(
            adapter, session_id="s", project_id="p", tool="chef", stage="test"
        )
    assert excinfo.value.reason == "cli_unavailable:inspec"
    assert excinfo.value.tool == "chef"
    assert excinfo.value.program == "inspec"
    assert "LICENSE-README" in excinfo.value.message
    # THE honesty criterion: zero adapter statements - not even a read.
    assert adapter.calls == []


# ---------------------------------------------------------------------------
# 3. Happy path: row precedes work, terminal fields, event shapes
# ---------------------------------------------------------------------------


@pytest.fixture
def workspace_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path))
    return tmp_path


async def test_queued_row_precedes_the_stream_and_terminal_row_is_honest(
    workspace_root: Path, monkeypatch: pytest.MonkeyPatch
):
    adapter = RecordingAdapter()
    fake, stream_calls = _fake_stream(adapter, {"exit_code": 0, "timed_out": False, "output_tail": "Playbook parse OK\n"})
    monkeypatch.setattr(cm_runner, "run_stream", fake)

    events: List[Tuple[str, Dict[str, Any]]] = []
    body = await run_cm_stage(
        adapter,
        session_id="sess-1",
        project_id="proj-1",
        tool="ansible",
        stage="syntax-check",
        created_by="uid-alice",
        on_event=lambda event, payload: events.append((event, payload)),
    )

    # The queued row was committed BEFORE run_stream was invoked.
    assert stream_calls, "run_stream was never called"
    assert adapter.writes_at_stream_time is not None and adapter.writes_at_stream_time >= 2
    # The queued INSERT is recorded, and run_stream observed >= 2 committed
    # writes at the moment it was invoked (binding + queued row).
    assert any("INSERT INTO cm_runs" in sql for _, sql, _ in adapter.calls)
    queued = adapter.writes("INSERT INTO cm_runs")[0]
    assert queued["status"] == "queued"
    assert queued["celery_task_id"] is None
    assert queued["kind"] == "verify"

    # The plan audit stamp carries the exact argv vector.
    plan = adapter.writes("SET image =")[0]
    assert plan["argv"] == json.dumps(["ansible-playbook", "--syntax-check", "site.yml"])
    assert plan["image"].startswith("iacgenie-runner-cm-ansible:")

    finish = _finish_params(adapter)
    assert finish["status"] == "succeeded"
    assert finish["exit_code"] == 0
    assert finish["error"] is None
    summary = json.loads(finish["summary"])
    assert summary["cm_stage"] == "syntax-check"
    assert summary["tool"] == "ansible"
    assert summary["timed_out"] is False
    assert finish["log_tail"] == "Playbook parse OK\n"

    assert body["ok"] is True
    assert body["stage"] == "syntax-check"
    assert body["tool"] == "ansible"
    assert body["exit_code"] == 0
    assert body["stdout_tail"] == "Playbook parse OK\n"
    assert body["stderr_tail"] == ""
    assert body["diagnostics"] == []
    assert body["artifacts"] == {}

    kinds = [event for event, _ in events]
    assert cm_runner.EVENT_LOG in kinds
    assert cm_runner.EVENT_COMPLETE in kinds
    complete = next(payload for event, payload in events if event == cm_runner.EVENT_COMPLETE)
    assert complete["run_id"] == body["run_id"]
    assert complete["exit_code"] == 0
    assert "duration_ms" in complete


@pytest.mark.parametrize(
    ("result", "expect_ok", "expect_status", "expect_error"),
    [
        ({"exit_code": 1, "timed_out": False, "output_tail": "boom"}, False, "failed", "exit_1"),
        ({"exit_code": None, "timed_out": True, "output_tail": "killed"}, False, "failed", "timeout"),
        ({"exit_code": 2, "timed_out": False, "output_tail": "changes applied"}, True, "succeeded", None),
    ],
)
async def test_terminal_fields_for_exit_1_timeout_and_puppet_exit_2(
    workspace_root: Path, monkeypatch: pytest.MonkeyPatch, result, expect_ok, expect_status, expect_error
):
    adapter = RecordingAdapter()
    fake, _ = _fake_stream(adapter, result)
    monkeypatch.setattr(cm_runner, "run_stream", fake)

    events: List[Tuple[str, Dict[str, Any]]] = []
    body = await run_cm_stage(
        adapter,
        session_id="sess-1",
        project_id="proj-1",
        tool="puppet",
        stage="apply",
        on_event=lambda event, payload: events.append((event, payload)),
    )

    assert body["ok"] is expect_ok
    finish = _finish_params(adapter)
    assert finish["status"] == expect_status
    assert finish["error"] == expect_error
    if expect_error == "timeout":
        assert json.loads(finish["summary"])["timed_out"] is True
    if expect_ok:
        assert cm_runner.EVENT_COMPLETE in [event for event, _ in events]
    else:
        failed = next(payload for event, payload in events if event == cm_runner.EVENT_FAILED)
        assert failed["error"] == expect_error


async def test_runtime_error_leaves_a_failed_row_and_propagates(
    workspace_root: Path, monkeypatch: pytest.MonkeyPatch
):
    adapter = RecordingAdapter()
    fake, _ = _fake_stream(adapter, {}, exc=cm_runner.CmRuntimeError("docker CLI not found"))
    monkeypatch.setattr(cm_runner, "run_stream", fake)

    with pytest.raises(cm_runner.CmRuntimeError):
        await run_cm_stage(adapter, session_id="s", project_id="p", tool="ansible", stage="lint")

    finish = _finish_params(adapter)
    assert finish["status"] == "failed"
    assert finish["error"] == "runtime_unavailable"


async def test_argv_rejection_closes_the_row_and_raises_422_flavour(
    workspace_root: Path, monkeypatch: pytest.MonkeyPatch
):
    adapter = RecordingAdapter()
    monkeypatch.setattr(
        cm_runner,
        "validate_argv",
        lambda tool, argv: (_ for _ in ()).throw(cm_runner.CmArgvRejected("nope")),
    )
    with pytest.raises(CmStageArgvRejected):
        await run_cm_stage(adapter, session_id="s", project_id="p", tool="ansible", stage="lint")
    finish = _finish_params(adapter)
    assert finish["status"] == "failed"
    assert finish["error"].startswith("argv_rejected:CmArgvRejected")


async def test_missing_adapter_is_unavailable_not_a_crash(workspace_root: Path):
    with pytest.raises(cm_stages.CmStageUnavailable):
        await run_cm_stage(None, session_id="s", project_id="p", tool="ansible", stage="lint")


# ---------------------------------------------------------------------------
# 4. Puppet manifest materialisation (decision 9)
# ---------------------------------------------------------------------------


def test_prepare_workspace_writes_site_pp_for_puppet_inline_content(workspace_root: Path):
    workspace = cm_runner.prepare_workspace(
        "proj-pp",
        {
            "id": "bind-pp",
            "cm_type": "puppet",
            "inventory": {},
            "config": {"playbook_content": "package { 'nginx': ensure => installed }\n"},
        },
    )
    manifest = workspace / cm_runner.SITE_MANIFEST_FILENAME
    assert manifest.is_file()
    assert manifest.read_text(encoding="utf-8").startswith("package {")


def test_ensure_puppet_manifest_copies_repo_materialised_site_yml(workspace_root: Path):
    workspace = workspace_root / "proj-copy"
    workspace.mkdir(parents=True)
    (workspace / "site.yml").write_text("manifest bytes\n", encoding="utf-8")
    cm_stages._ensure_puppet_manifest(workspace)
    assert (workspace / "site.pp").read_text(encoding="utf-8") == "manifest bytes\n"


# ---------------------------------------------------------------------------
# 5. deploy sentinel -> sandbox chain gates propagate honestly
# ---------------------------------------------------------------------------


async def test_deploy_delegates_to_run_sandbox_deploy(monkeypatch: pytest.MonkeyPatch):
    captured: Dict[str, Any] = {}

    async def fake_deploy(adapter, *, session_id, project_id, tool, created_by=None, on_event=None):
        captured.update(
            {"adapter": adapter, "session_id": session_id, "project_id": project_id, "tool": tool}
        )
        return {"ok": True, "stage": "deploy", "sim": True}

    monkeypatch.setattr(cm_stages, "run_sandbox_deploy", fake_deploy)
    adapter = RecordingAdapter()
    body = await run_cm_stage(
        adapter, session_id="s", project_id="p", tool="ansible", stage="deploy"
    )
    assert body["sim"] is True
    assert captured == {"adapter": adapter, "session_id": "s", "project_id": "p", "tool": "ansible"}


async def test_sandbox_deploy_refuses_when_the_policy_is_disabled(monkeypatch: pytest.MonkeyPatch):
    from services import cm_sim_profiles

    async def disabled_policy(project_id: str):
        return cm_sim_profiles.CmSimPolicy(
            project_id=project_id, cm_tool="ansible", enabled=False, profile="container-native"
        )

    monkeypatch.setattr(cm_sim_profiles, "resolve_policy", disabled_policy)
    adapter = RecordingAdapter()
    with pytest.raises(CmStageRefused) as excinfo:
        await cm_stages.run_sandbox_deploy(
            adapter, session_id="s", project_id="p", tool="ansible"
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "SANDBOX_DISABLED"
    assert adapter.calls == []
