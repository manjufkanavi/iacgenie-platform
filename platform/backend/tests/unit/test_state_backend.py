# SPDX-License-Identifier: MPL-2.0
"""F2.1 remote OpenTofu state - pure-unit tests (no MinIO, no DB, no tofu).

Strategy cloned from ``tests/unit/test_cm_runner.py``: everything is exercised
against TEMPORARY DIRECTORIES and monkeypatched environment, so the assertions
are about WHAT the hook would write and WHAT environment a tofu child would
receive - never about a real bucket or a real binary.

Covered (mirrors the F2.1 plan's test matrix):
  * :func:`services.state_backend.render_backend_tf` - native locking, bucket /
    key / endpoint substitution, and the absolute absence of credentials;
  * :meth:`StateBackendService.ensure_workspace_backend` - disabled => no files,
    enabled => generated block + marker + ``.gitignore`` + a THREE-key overlay,
    project attribution from ``.iacgenie-tofu.json`` with a session-id fallback,
    idempotent re-runs, simulated sandboxes skipped;
  * the runner integration - ``CHILD_ENV_HOOK`` contributes to ``_child_env``,
    a raising hook degrades instead of failing, and ``init`` gains
    ``-reconfigure -force-copy`` ONLY when the generated block exists.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_backend.py -q
"""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import state_backend  # noqa: E402
from services import tofu_runner  # noqa: E402
from services.state_backend import (  # noqa: E402
    GEN_BACKEND_FILENAME,
    GITIGNORE_ENTRIES,
    MARKER_FILENAME,
    StateBackendService,
    render_backend_tf,
)

SESSION = "sess-abc123"
PROJECT = "proj-42"
ACCESS_KEY = "minio-admin-key"
SECRET_KEY = "***"


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _enable_remote_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Turn F2.1 on and point the sandbox root at a temporary directory.

    The F2.1 knobs are plain environment (read at call time); the MinIO
    coordinates come from ``StorageConfig``, a singleton built ONCE at import -
    so they are patched on the INSTANCE. Setting the env var alone would only
    work when this module happened to be imported first, which is exactly the
    kind of order-dependent flakiness unit tests must not have.
    """
    root = tmp_path / "sandboxes"
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("WORKSPACE_ROOT", str(root))
    monkeypatch.setenv(state_backend.ENABLED_ENV, "true")
    monkeypatch.setenv(state_backend.ENDPOINT_ENV, "http://minio:9000")
    _set_storage(
        monkeypatch,
        MINIO_STATE_BUCKET="state",
        MINIO_REGION="eu-central-1",
        MINIO_ACCESS_KEY=ACCESS_KEY,
        MINIO_SECRET_KEY=SECRET_KEY,
    )
    return root


def _set_storage(monkeypatch: pytest.MonkeyPatch, **attrs: Any) -> Any:
    """Patch the storage-config singleton (it is built once, at import time)."""
    config = state_backend._storage()
    for name, value in attrs.items():
        monkeypatch.setattr(type(config), name, value, raising=False)
        monkeypatch.setattr(config, name, value, raising=False)
    return config


def _make_workspace(root: Path, session_id: str, project_id: Optional[str]) -> Path:
    """Create one sandbox, optionally with GT-2 session-ownership meta."""
    workspace = root / session_id
    workspace.mkdir(parents=True, exist_ok=True)
    if project_id is not None:
        (workspace / ".iacgenie-tofu.json").write_text(
            json.dumps({"user_id": "uid-1", "project_id": project_id}),
            encoding="utf-8",
        )
    return workspace


@pytest.fixture(autouse=True)
def _clear_runner_hook() -> Any:
    """Never leak a registered hook into another test module."""
    original = tofu_runner.CHILD_ENV_HOOK
    yield
    tofu_runner.CHILD_ENV_HOOK = original


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_rendered_block_enables_native_locking_and_never_carries_credentials():
    hcl = render_backend_tf(
        bucket="state",
        key="iacgenie/states/proj-42/sess-abc123.tfstate",
        region="eu-central-1",
        endpoint="http://minio:9000",
    )

    # Native locking: S3 conditional writes, NOT a DynamoDB lease table.
    assert "use_lockfile               = true" in hcl
    assert "dynamodb_table" not in hcl
    assert 'backend "s3"' in hcl
    # Substitutions actually landed.
    assert '"state"' in hcl
    assert '"iacgenie/states/proj-42/sess-abc123.tfstate"' in hcl
    assert '"eu-central-1"' in hcl
    assert '"http://minio:9000"' in hcl
    # MinIO realities.
    assert "force_path_style           = true" in hcl
    # OpenTofu (not Terraform) spelling: an object-valued ARGUMENT.
    assert 'endpoints                    = { s3 = "http://minio:9000" }' in hcl
    assert "endpoints {" not in hcl
    # THE SECURITY PROPERTY: the file may be committed nowhere and shown to
    # anybody - so it must not contain a credential-shaped token.
    lowered = hcl.lower()
    for forbidden in ("access_key", "secret", "password", "token", ACCESS_KEY, SECRET_KEY):
        assert forbidden.lower() not in lowered


def test_rendered_block_escapes_quotes_so_hcl_cannot_break_out():
    hcl = render_backend_tf(
        bucket='sta"te', key="k", region="r", endpoint="http://minio:9000"
    )

    assert 'sta\\"te' in hcl  # the embedded quote survived as an escaped literal


def test_render_is_pure_same_input_same_bytes():
    first = render_backend_tf(bucket="b", key="k", region="r", endpoint="e")
    second = render_backend_tf(bucket="b", key="k", region="r", endpoint="e")

    assert first == second


# ---------------------------------------------------------------------------
# The runner hook body
# ---------------------------------------------------------------------------


def test_disabled_switch_materialises_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _enable_remote_state(monkeypatch, tmp_path)
    monkeypatch.setenv(state_backend.ENABLED_ENV, "false")
    workspace = _make_workspace(root, SESSION, PROJECT)

    assert state_backend.enabled() is False
    assert StateBackendService().ensure_workspace_backend(SESSION) is None
    assert sorted(p.name for p in workspace.iterdir()) == [".iacgenie-tofu.json"]


def test_absent_variable_means_disabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(state_backend.ENABLED_ENV, raising=False)

    assert state_backend.enabled() is False
    # Every truthy spelling the docs promise.
    for value in ("true", "TRUE", "1", "yes", "on"):
        monkeypatch.setenv(state_backend.ENABLED_ENV, value)
        assert state_backend.enabled() is True
    for junk in ("", "0", "no", "banana"):
        monkeypatch.setenv(state_backend.ENABLED_ENV, junk)
        assert state_backend.enabled() is False


def test_enabled_writes_block_marker_and_gitignore_then_returns_three_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_remote_state(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)

    overlay = StateBackendService().ensure_workspace_backend(SESSION)

    assert overlay == {
        "AWS_ACCESS_KEY_ID": ACCESS_KEY,
        "AWS_SECRET_ACCESS_KEY": SECRET_KEY,
        "AWS_REGION": "eu-central-1",
    }
    generated = (workspace / GEN_BACKEND_FILENAME).read_text(encoding="utf-8")
    assert "use_lockfile               = true" in generated
    assert f'key                        = "iacgenie/states/{PROJECT}/{SESSION}.tfstate"' in generated
    assert SECRET_KEY not in generated  # credentials live in the ENV, not on disk

    marker = json.loads((workspace / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker == {
        "enabled": True,
        "bucket": "state",
        "key": f"iacgenie/states/{PROJECT}/{SESSION}.tfstate",
        "project_id": PROJECT,
    }

    gitignore = (workspace / ".gitignore").read_text(encoding="utf-8")
    for entry in GITIGNORE_ENTRIES:
        assert entry in gitignore


def test_project_id_comes_from_session_meta_and_falls_back_to_the_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_remote_state(monkeypatch, tmp_path)
    attributed = _make_workspace(root, "sess-with-meta", PROJECT)
    anonymous = _make_workspace(root, "sess-no-meta", None)

    StateBackendService().ensure_workspace_backend("sess-with-meta")
    StateBackendService().ensure_workspace_backend("sess-no-meta")

    attributed_key = json.loads(
        (attributed / MARKER_FILENAME).read_text(encoding="utf-8")
    )["key"]
    anonymous_key = json.loads((anonymous / MARKER_FILENAME).read_text(encoding="utf-8"))["key"]
    assert attributed_key == f"iacgenie/states/{PROJECT}/sess-with-meta.tfstate"
    assert anonymous_key == "iacgenie/states/sess-no-meta/sess-no-meta.tfstate"


def test_missing_credentials_mean_local_state_instead_of_broken_sigv4(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """An empty key would turn every stage into an opaque signing failure."""
    root = _enable_remote_state(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    _set_storage(monkeypatch, MINIO_ACCESS_KEY="", MINIO_SECRET_KEY="")

    assert StateBackendService().ensure_workspace_backend(SESSION) is None
    # Nothing was written, so no generated block can force -reconfigure later.
    assert not (workspace / GEN_BACKEND_FILENAME).exists()
    assert not (workspace / MARKER_FILENAME).exists()


def test_missing_workspace_is_skipped_quietly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _enable_remote_state(monkeypatch, tmp_path)

    assert StateBackendService().ensure_workspace_backend("ghost-session") is None


def test_hostile_session_id_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _enable_remote_state(monkeypatch, tmp_path)
    _make_workspace(root, "../escape", PROJECT)

    for hostile in ("../escape", "", "with space", None):
        assert StateBackendService().ensure_workspace_backend(hostile) is None


def test_rerun_is_idempotent_and_heals_a_retargeted_bucket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_remote_state(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    service = StateBackendService()

    service.ensure_workspace_backend(SESSION)
    first_gitignore = (workspace / ".gitignore").read_text(encoding="utf-8")
    service.ensure_workspace_backend(SESSION)
    second_gitignore = (workspace / ".gitignore").read_text(encoding="utf-8")

    # No duplicated lines, no churn.
    assert first_gitignore.count(GEN_BACKEND_FILENAME) == 1
    assert first_gitignore == second_gitignore
    assert sum(1 for line in second_gitignore.splitlines() if line == MARKER_FILENAME) == 1

    # Somebody moves the bucket: the next stage regenerates the block.
    _set_storage(monkeypatch, MINIO_STATE_BUCKET="states-v2")
    service.ensure_workspace_backend(SESSION)
    regenerated = (workspace / GEN_BACKEND_FILENAME).read_text(encoding="utf-8")
    assert '"states-v2"' in regenerated
    assert json.loads((workspace / MARKER_FILENAME).read_text(encoding="utf-8"))[
        "bucket"
    ] == "states-v2"
    # ...and the gitignore grew by nothing.
    assert (workspace / ".gitignore").read_text(encoding="utf-8") == second_gitignore


def test_existing_gitignore_keeps_its_contents_and_gains_only_the_missing_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_remote_state(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    (workspace / ".gitignore").write_text(".terraform/\n*.tfvars\n", encoding="utf-8")

    StateBackendService().ensure_workspace_backend(SESSION)

    lines = (workspace / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines[0] == ".terraform/"
    assert "*.tfvars" in lines
    for entry in GITIGNORE_ENTRIES:
        assert entry in lines


@pytest.mark.parametrize(
    "marker",
    [
        "sim_state.json",       # services.sim_lifecycle.SIM_STATE_FILENAME
        "destroy.claim",        # services.sim_lifecycle.CLAIM_FILENAME
        "provider_overrides.tf",  # services.sim_profiles.PROVIDER_OVERRIDES_FILENAME
        "sim_report.json",      # services.sim_profiles.SIM_REPORT_FILENAME
    ],
)
def test_simulated_sandboxes_keep_local_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: str
):
    """Ephemeral floci stacks must not litter the real state bucket."""
    root = _enable_remote_state(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    (workspace / marker).write_text("{}\n", encoding="utf-8")

    assert StateBackendService().ensure_workspace_backend(SESSION) is None
    assert not (workspace / GEN_BACKEND_FILENAME).exists()


def test_explicit_sim_flag_in_session_meta_also_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_remote_state(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    (workspace / ".iacgenie-tofu.json").write_text(
        json.dumps({"project_id": PROJECT, "sim": True}), encoding="utf-8"
    )

    assert StateBackendService().ensure_workspace_backend(SESSION) is None


def test_key_prefix_environment_var_renames_the_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_remote_state(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    monkeypatch.setenv(state_backend.KEY_PREFIX_ENV, "org-a/tofu")

    StateBackendService().ensure_workspace_backend(SESSION)

    marker = json.loads((workspace / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker["key"] == f"org-a/tofu/{PROJECT}/{SESSION}.tfstate"


def test_child_endpoint_defaults_to_the_storage_endpoint(
    monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv(state_backend.ENDPOINT_ENV, raising=False)
    monkeypatch.setattr(
        state_backend, "_storage", lambda: type("C", (), {"MINIO_ENDPOINT": "http://minio:9000/"})()
    )

    assert state_backend.child_endpoint() == "http://minio:9000"


# ---------------------------------------------------------------------------
# Provisioning (fake MinIO client + fake adapter - no bucket, no database)
# ---------------------------------------------------------------------------


class FakeMinio:
    """Records the calls ``provision_bucket`` would make against MinIO."""

    instances: List["FakeMinio"] = []

    def __init__(self, *, exists: bool = False, explode: bool = False) -> None:
        self.exists = exists
        self.explode = explode
        self.made: List[str] = []
        self.versioned: List[tuple] = []
        FakeMinio.instances.append(self)

    def bucket_exists(self, bucket: str) -> bool:
        if self.explode:
            raise RuntimeError("minio unreachable")
        return self.exists

    def make_bucket(self, bucket: str) -> None:
        self.made.append(bucket)
        self.exists = True

    def set_bucket_versioning(self, bucket: str, config: Any) -> None:
        self.versioned.append((bucket, config.status))

    def get_bucket_versioning(self, bucket: str) -> Any:
        return type("Cfg", (), {"status": "Enabled"})()


class FakeAdapter:
    """Just enough SQL surface for the ``project_state_backends`` statements."""

    def __init__(self, rows: Optional[List[Any]] = None, project_ids: Optional[List[str]] = None):
        self.rows = rows if rows is not None else [("proj-42", True, "state", "iacgenie/states", None, None)]
        self.project_ids = project_ids if project_ids is not None else ["proj-42", "proj-7"]
        self.statements: List[tuple] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        self.statements.append((sql.strip().split()[0], dict(params or {})))
        if sql.strip().upper().startswith("SELECT ID FROM PROJECTS"):
            return [(pid,) for pid in self.project_ids]
        return list(self.rows)

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return await self.execute_query(sql, params)


@pytest.fixture(autouse=True)
def _reset_minio_double() -> Any:
    FakeMinio.instances = []
    yield
    FakeMinio.instances = []


def _install_doubles(
    monkeypatch: pytest.MonkeyPatch,
    *,
    minio: Optional[FakeMinio] = None,
    adapter: Optional[FakeAdapter] = None,
) -> FakeMinio:
    client = minio or FakeMinio()
    monkeypatch.setattr(state_backend, "_minio_client", lambda: client)
    monkeypatch.setattr(state_backend, "_adapter", lambda: adapter)
    return client


def test_provision_creates_the_bucket_turns_versioning_on_and_upserts_rows(
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = FakeAdapter()
    client = _install_doubles(monkeypatch, adapter=adapter)

    assert asyncio.run(StateBackendService().provision_bucket(["proj-42"])) is True

    assert client.made == ["state"]                       # bucket created
    assert client.versioned == [("state", "Enabled")]    # VERSIONING is mandatory
    verbs = [verb for verb, _params in adapter.statements]
    # Exactly one row written, and NO project enumeration: an explicit list is
    # honoured verbatim instead of silently widening to every project.
    assert verbs == ["INSERT"]


def test_provision_without_ids_touches_every_project(
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = FakeAdapter(project_ids=["proj-1", "proj-2", "proj-3"])
    _install_doubles(monkeypatch, adapter=adapter)

    assert asyncio.run(StateBackendService().provision_bucket()) is True

    inserts = [params for verb, params in adapter.statements if verb == "INSERT"]
    assert [params["project_id"] for params in inserts] == ["proj-1", "proj-2", "proj-3"]


def test_provision_reports_false_when_storage_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = FakeAdapter()
    _install_doubles(monkeypatch, minio=FakeMinio(explode=True), adapter=adapter)

    assert asyncio.run(StateBackendService().provision_bucket(["proj-42"])) is False
    assert adapter.statements == []  # no row is promised when the bucket is missing


def test_set_project_setting_round_trips_through_the_adapter(
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = FakeAdapter(rows=[("proj-42", False, "state", "org-a/tofu", None, None)])
    _install_doubles(monkeypatch, adapter=adapter)

    row = asyncio.run(
        StateBackendService().set_project_setting("proj-42", enabled=False, key_prefix="org-a/tofu")
    )

    assert row["project_id"] == "proj-42"
    assert row["enabled"] is False
    assert row["key_prefix"] == "org-a/tofu"
    assert any(verb == "INSERT" for verb, _ in adapter.statements)  # upsert fired


def test_list_backends_reports_versioning_and_names(
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = FakeAdapter(
        rows=[("proj-42", True, "state", "iacgenie/states", None, None, "Web stack")]
    )
    _install_doubles(monkeypatch, adapter=adapter)

    rows = asyncio.run(StateBackendService().list_backends())

    assert rows == [
        {
            "project_id": "proj-42",
            "name": "Web stack",
            "enabled": True,
            "bucket": "state",
            "key_prefix": "iacgenie/states",
            "created_at": None,
            "updated_at": None,
            "versioning": True,
        }
    ]


def test_describe_backend_renders_a_placeholder_block_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = FakeAdapter()
    _install_doubles(monkeypatch, adapter=adapter)

    description = asyncio.run(StateBackendService().describe_backend("proj-42"))

    assert description is not None
    assert description["lock_mode"] == "s3-native-lockfile"
    assert description["key_template"] == "iacgenie/states/{project_id}/{session_id}.tfstate"
    assert "{project_id}" in description["backend_hcl"]
    lowered = description["backend_hcl"].lower()
    for forbidden in ("access_key", "secret", "password"):
        assert forbidden not in lowered


def test_describe_backend_is_none_for_an_unknown_project(
    monkeypatch: pytest.MonkeyPatch,
):
    _install_doubles(monkeypatch, adapter=FakeAdapter(rows=[]))

    assert asyncio.run(StateBackendService().describe_backend("nobody")) is None


def test_no_database_means_no_pretended_rows(monkeypatch: pytest.MonkeyPatch):
    _install_doubles(monkeypatch, adapter=None)

    service = StateBackendService()
    assert asyncio.run(service.get_project_setting("proj-42")) == {}
    assert asyncio.run(service.list_backends()) == []
    assert asyncio.run(service.set_project_setting("proj-42", enabled=True, key_prefix=None)) == {}


# ---------------------------------------------------------------------------
# Runner integration (CHILD_ENV_HOOK)
# ---------------------------------------------------------------------------


def test_child_env_includes_the_hook_overlay_but_extra_env_still_wins(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        tofu_runner,
        "CHILD_ENV_HOOK",
        lambda sid: {"AWS_ACCESS_KEY_ID": f"ak-{sid}", "AWS_REGION": "us-east-1"},
    )
    runner = tofu_runner.TofuRunner(workspace_root="/tmp/x", mode="inline")

    env = runner._child_env(None, SESSION)
    assert env["AWS_ACCESS_KEY_ID"] == f"ak-{SESSION}"
    assert env["AWS_REGION"] == "us-east-1"

    # Simulation overrides are merged LAST and therefore win over the hook.
    env = runner._child_env({"AWS_ACCESS_KEY_ID": "sim"}, SESSION)
    assert env["AWS_ACCESS_KEY_ID"] == "sim"

    # No session id => the hook is not consulted at all.
    assert "AWS_ACCESS_KEY_ID" not in runner._child_env(None, None)


def test_a_raising_hook_degrades_to_local_state_instead_of_breaking_the_stage(
    monkeypatch: pytest.MonkeyPatch, caplog: Any
):
    def boom(sid: str) -> Dict[str, str]:
        raise RuntimeError("minio exploded")

    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", boom)
    runner = tofu_runner.TofuRunner(workspace_root="/tmp/x", mode="inline")

    env = runner._child_env(None, SESSION)  # must NOT raise

    assert "AWS_ACCESS_KEY_ID" not in env
    assert "CHECKPOINT_DISABLE" in env  # the allow-list still applied
    assert any(record.levelname == "WARNING" for record in caplog.records)


def test_allow_list_still_strips_ambient_minio_secrets(
    monkeypatch: pytest.MonkeyPatch,
):
    """VFY-4.1 is untouched: the hook is the ONLY door, and it opens narrowly."""
    monkeypatch.setenv("MINIO_SECRET_KEY", "ambient-minio-secret")
    monkeypatch.setenv("JWT_SECRET", "jwt-secret-value")
    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", None)
    runner = tofu_runner.TofuRunner(workspace_root="/tmp/x", mode="inline")

    env = runner._child_env(None, SESSION)

    assert "MINIO_SECRET_KEY" not in env
    assert "JWT_SECRET" not in env


def test_install_runner_hook_registers_a_wrapped_callback_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_remote_state(monkeypatch, tmp_path)
    _make_workspace(root, SESSION, PROJECT)
    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", None)

    assert state_backend.install_runner_hook() is True
    first = tofu_runner.CHILD_ENV_HOOK
    assert state_backend.install_runner_hook() is True
    assert tofu_runner.CHILD_ENV_HOOK is first  # registered ONCE

    assert tofu_runner.CHILD_ENV_HOOK(SESSION)["AWS_ACCESS_KEY_ID"] == ACCESS_KEY

    # The wrapper swallows a body that explodes: the stage keeps running.
    def explode(sid: str) -> None:
        raise OSError("disk on fire")

    monkeypatch.setattr(StateBackendService, "ensure_workspace_backend", explode)
    assert tofu_runner.CHILD_ENV_HOOK(SESSION) is None


def test_init_argv_gains_reconfigure_only_when_the_generated_block_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    runner = tofu_runner.TofuRunner(workspace_root=str(tmp_path), mode="inline")
    workspace = tmp_path / SESSION
    workspace.mkdir()

    plain = runner._build_argv("init", workspace)
    assert plain == ["tofu", "init", "-input=false", "-no-color"]

    (workspace / GEN_BACKEND_FILENAME).write_text("// generated\n", encoding="utf-8")
    adopted = runner._build_argv("init", workspace)
    assert adopted == [
        "tofu",
        "init",
        "-input=false",
        "-no-color",
        "-reconfigure",
        "-force-copy",
    ]

    # Other stages are untouched by the generated block.
    plan = runner._build_argv("plan", workspace)
    assert "-reconfigure" not in plan
    assert plan[-1] == "-out=tfplan"


def test_full_stage_run_feeds_the_hook_into_the_spawned_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """End-to-end proof through ``_run_impl``: the child env carries the creds."""
    root = _enable_remote_state(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", None)
    state_backend.install_runner_hook()

    spawned: Dict[str, Any] = {}

    class FakeProc:
        returncode = 0
        killed = False

        async def communicate(self):
            return (b"OpenTofu initialized.\n", b"")

        def kill(self) -> None:  # pragma: no cover - not exercised
            self.killed = True

        async def wait(self) -> int:  # pragma: no cover - not exercised
            return 0

    async def fake_spawn(*argv, **kwargs):
        spawned["argv"] = list(argv)
        spawned["env"] = kwargs.get("env")
        spawned["cwd"] = kwargs.get("cwd")
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

    runner = tofu_runner.TofuRunner(workspace_root=str(root), mode="inline")
    result = asyncio.run(runner.run(SESSION, "init"))

    assert result.ok is True
    assert spawned["env"]["AWS_ACCESS_KEY_ID"] == ACCESS_KEY
    assert (workspace / GEN_BACKEND_FILENAME).is_file()
    assert spawned["argv"][1] == "init"
    assert "-reconfigure" in spawned["argv"]  # block existed by init time
