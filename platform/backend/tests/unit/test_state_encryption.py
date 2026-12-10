# SPDX-License-Identifier: MPL-2.0
"""F2.2 OpenBao KEKs + OpenTofu state encryption - pure-unit tests.

Strategy cloned from ``tests/unit/test_state_backend.py``: everything runs
against TEMPORARY DIRECTORIES, monkeypatched environment, a FAKE OpenBao
transport and a FAKE adapter - so the assertions are about WHAT the hook writes,
WHAT a tofu child would receive and HOW an outage is reported, never about a
real vault or a real database.

Covered (mirrors the F2.2 plan's test matrix):
  * :func:`services.state_encryption.render_encryption_tf` - purity, HCL-quote
    escaping, key-length/algorithm validation, the enforced flag, and the
    absolute absence of a token;
  * the env knobs and their fallback chains;
  * :meth:`StateEncryptionService.ensure_workspace_encryption` - disabled /
    malformed id / missing sandbox / simulated sandbox / missing token all
    degrade to ``None``; the happy path writes the generated block, the marker
    and the ``.gitignore`` entries and returns the ``BAO_*`` overlay;
  * the service against a scripted OpenBao - mount tolerance, key adoption,
    rotation bookkeeping and honest ``False`` propagation;
  * the runner-hook MERGE - F2.2 adds keys to the F2.1 overlay and can never
    take the F2.1 wiring down with it.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_encryption.py -q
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
from services import state_encryption  # noqa: E402
from services import tofu_runner  # noqa: E402
from services.state_encryption import (  # noqa: E402
    GEN_ENCRYPTION_FILENAME,
    GITIGNORE_ENTRIES,
    MARKER_FILENAME,
    BaoError,
    StateEncryptionService,
    render_encryption_tf,
)

SESSION = "sess-enc123"
PROJECT = "proj-42"
TOKEN = "***"
ADDR = "http://openbao:8200"


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _enable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Turn F2.2 on and point the sandbox root at a temporary directory."""
    root = tmp_path / "sandboxes"
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("WORKSPACE_ROOT", str(root))
    monkeypatch.setenv(state_encryption.ENABLED_ENV, "true")
    monkeypatch.setenv(state_encryption.ADDR_ENV, ADDR)
    monkeypatch.setenv(state_encryption.TOKEN_ENV, TOKEN)
    return root


def _set_storage(monkeypatch: pytest.MonkeyPatch, **attrs: Any) -> Any:
    """Patch the storage-config singleton (built once, at import time)."""
    config = state_encryption._storage()
    for name, value in attrs.items():
        monkeypatch.setattr(type(config), name, value, raising=False)
        monkeypatch.setattr(config, name, value, raising=False)
    return config


def _make_workspace(root: Path, session_id: str, project_id: Optional[str]) -> Path:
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


@pytest.fixture(autouse=True)
def _configured_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test STARTS from a configured vault.

    Individual tests then unconfigure whatever they are proving about (missing
    token, missing address, disabled toggle) - which keeps the "happy path"
    fixtures tiny and makes each negative test state its own precondition.
    """
    monkeypatch.setenv(state_encryption.ADDR_ENV, ADDR)
    monkeypatch.setenv(state_encryption.TOKEN_ENV, TOKEN)


# ---------------------------------------------------------------------------
# Rendering (PURE)
# ---------------------------------------------------------------------------


def test_render_matches_the_documented_opentofu_shape():
    hcl = render_encryption_tf(
        key_name="iacgenie-state-proj-42",
        address=ADDR,
        transit_path="/transit",
        key_length=32,
    )

    assert 'key_provider "openbao" "iacgenie_state"' in hcl
    assert 'method "aes_gcm" "iacgenie_state"' in hcl
    assert "keys = key_provider.openbao.iacgenie_state" in hcl
    assert "state {" in hcl and "plan {" in hcl
    assert "enforced = true" in hcl
    assert "method   = method.aes_gcm.iacgenie_state" in hcl
    assert 'key_name            = "iacgenie-state-proj-42"' in hcl
    assert f'address             = "{ADDR}"' in hcl
    assert 'transit_engine_path = "/transit"' in hcl
    assert "key_length          = 32" in hcl


def test_render_is_pure_same_input_same_bytes():
    first = render_encryption_tf(
        key_name="k", address=ADDR, transit_path="/transit", key_length=32
    )
    second = render_encryption_tf(
        key_name="k", address=ADDR, transit_path="/transit", key_length=32
    )

    assert first == second


def test_render_never_carries_a_token():
    """THE security property: the file may be committed nowhere, shown to
    anybody - so no credential-shaped token may appear in it."""
    hcl = render_encryption_tf(
        key_name="k", address=ADDR, transit_path="/transit", key_length=32
    )

    lowered = hcl.lower()
    for forbidden in ("token", "secret", "password", TOKEN, "hvs.", "bearer"):
        assert forbidden.lower() not in lowered


def test_render_escapes_quotes_so_hcl_cannot_break_out():
    hcl = render_encryption_tf(
        key_name='evil"name', address=ADDR, transit_path="/transit", key_length=32
    )

    assert 'evil\\"name' in hcl  # the embedded quote survived as an escaped literal


@pytest.mark.parametrize("length", [16, 24, 32])
def test_render_accepts_every_admitted_key_length(length: int):
    hcl = render_encryption_tf(
        key_name="k", address=ADDR, transit_path="/transit", key_length=length
    )

    assert f"key_length          = {length}" in hcl


@pytest.mark.parametrize("length", [0, 7, 33, 128, -32])
def test_render_refuses_any_other_key_length(length: int):
    with pytest.raises(ValueError):
        render_encryption_tf(
            key_name="k", address=ADDR, transit_path="/transit", key_length=length
        )


def test_render_validates_the_algorithm():
    with pytest.raises(ValueError):
        render_encryption_tf(
            key_name="k",
            address=ADDR,
            transit_path="/transit",
            key_length=32,
            algorithm="rot13",
        )

    bc = render_encryption_tf(
        key_name="k",
        address=ADDR,
        transit_path="/transit",
        key_length=32,
        algorithm="aes_gcmbc",
    )
    assert 'method "aes_gcmbc" "iacgenie_state"' in bc


@pytest.mark.parametrize("enforced", [True, False])
def test_enforced_flag_applies_to_both_state_and_plan(enforced: bool):
    hcl = render_encryption_tf(
        key_name="k",
        address=ADDR,
        transit_path="/transit",
        key_length=32,
        enforced=enforced,
    )
    expected = "enforced = true" if enforced else "enforced = false"

    assert hcl.count(expected) == 2  # state{} AND plan{}
    assert "enforced = fals" not in hcl.replace(expected, "")


# ---------------------------------------------------------------------------
# Environment knobs
# ---------------------------------------------------------------------------


def test_absent_variable_means_disabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(state_encryption.ENABLED_ENV, raising=False)

    assert state_encryption.enabled() is False
    for value in ("true", "TRUE", "1", "yes", "on"):
        monkeypatch.setenv(state_encryption.ENABLED_ENV, value)
        assert state_encryption.enabled() is True
    for junk in ("", "0", "no", "banana"):
        monkeypatch.setenv(state_encryption.ENABLED_ENV, junk)
        assert state_encryption.enabled() is False


def test_address_falls_back_through_ambient_and_storage(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(state_encryption.ADDR_ENV, "http://explicit:8200/")
    monkeypatch.setenv("OPENBAO_ADDR", "http://ambient:8200")
    _set_storage(monkeypatch, VAULT_ADDR="http://storage:8200")
    assert state_encryption.openbao_addr() == "http://explicit:8200"  # trailing slash trimmed

    monkeypatch.delenv(state_encryption.ADDR_ENV)
    assert state_encryption.openbao_addr() == "http://ambient:8200"

    monkeypatch.delenv("OPENBAO_ADDR")
    assert state_encryption.openbao_addr() == "http://storage:8200"


def test_token_has_no_default_and_is_only_read_from_its_own_knob(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv(state_encryption.TOKEN_ENV, raising=False)
    monkeypatch.setenv("VAULT_TOKEN", "ambient-must-not-be-guessed")
    _set_storage(monkeypatch, VAULT_TOKEN="ambient-must-not-be-guessed")

    assert state_encryption.token_present() is False
    assert state_encryption.openbao_token() == ""

    monkeypatch.setenv(state_encryption.TOKEN_ENV, "  s.deadbeef  ")
    assert state_encryption.token_present() is True
    assert state_encryption.openbao_token() == "s.deadbeef"  # trimmed, never padded


def test_transit_mount_normalises_slashes_and_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(state_encryption.TRANSIT_MOUNT_ENV, raising=False)
    assert state_encryption.transit_mount() == "transit"
    assert state_encryption.transit_path() == "/transit"  # provider wants the slash

    monkeypatch.setenv(state_encryption.TRANSIT_MOUNT_ENV, "/kms-state/")
    assert state_encryption.transit_mount() == "kms-state"
    assert state_encryption.transit_path() == "/kms-state"


def test_junk_key_length_degrades_instead_of_exploding(
    monkeypatch: pytest.MonkeyPatch, caplog: Any
):
    """A typo must shrink a knob, not take down every tofu stage."""
    monkeypatch.setenv(state_encryption.KEY_LENGTH_ENV, "banana")
    assert state_encryption.key_length() == 32
    monkeypatch.setenv(state_encryption.KEY_LENGTH_ENV, "17")
    assert state_encryption.key_length() == 32
    monkeypatch.setenv(state_encryption.KEY_LENGTH_ENV, "24")
    assert state_encryption.key_length() == 24
    assert any(record.levelname == "WARNING" for record in caplog.records)


def test_enforcement_defaults_to_yes_but_can_be_relaxed(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv(state_encryption.ENFORCED_ENV, raising=False)
    assert state_encryption.enforced_flag() is True
    monkeypatch.setenv(state_encryption.ENFORCED_ENV, "false")
    assert state_encryption.enforced_flag() is False


def test_key_names_are_derived_and_traversal_safe():
    assert state_encryption.key_name_for(PROJECT) == "iacgenie-state-proj-42"
    assert state_encryption.key_name_for("../../etc/passwd") == "iacgenie-state-etc-passwd"
    assert "/" not in state_encryption.key_name_for("../a/../b")
    # Degenerate input still yields a stable, prefix-only name.
    assert state_encryption.key_name_for("..///..") == "iacgenie-state"


def test_transit_key_type_is_the_one_openbao_actually_offers():
    """Measured against OpenBao 2.6: ``aesgcm-256`` is REJECTED, ``aes256-gcm96``
    is the real vocabulary. Pinning it here keeps a future 'correction' from
    breaking every provision with an opaque 400."""
    assert state_encryption.transit_key_type(32) == "aes256-gcm96"
    assert state_encryption.transit_key_type(16) == "aes256-gcm96"


# ---------------------------------------------------------------------------
# The runner hook body
# ---------------------------------------------------------------------------


def test_disabled_switch_materialises_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _enable(monkeypatch, tmp_path)
    monkeypatch.setenv(state_encryption.ENABLED_ENV, "false")
    workspace = _make_workspace(root, SESSION, PROJECT)

    assert StateEncryptionService().ensure_workspace_encryption(SESSION) is None
    assert sorted(p.name for p in workspace.iterdir()) == [".iacgenie-tofu.json"]


def test_hostile_session_id_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _enable(monkeypatch, tmp_path)
    _make_workspace(root, "../escape", PROJECT)

    for hostile in ("../escape", "", "with space", None):
        assert StateEncryptionService().ensure_workspace_encryption(hostile) is None


def test_missing_workspace_is_skipped_quietly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _enable(monkeypatch, tmp_path)

    assert StateEncryptionService().ensure_workspace_encryption("ghost-session") is None


@pytest.mark.parametrize(
    "marker",
    [
        "sim_state.json",
        "destroy.claim",
        "provider_overrides.tf",
        "sim_report.json",
    ],
)
def test_simulated_sandboxes_are_left_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: str
):
    root = _enable(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    (workspace / marker).write_text("{}\n", encoding="utf-8")

    assert StateEncryptionService().ensure_workspace_encryption(SESSION) is None
    assert not (workspace / GEN_ENCRYPTION_FILENAME).exists()


def test_explicit_sim_flag_in_session_meta_also_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    (workspace / ".iacgenie-tofu.json").write_text(
        json.dumps({"project_id": PROJECT, "sim": True}), encoding="utf-8"
    )

    assert StateEncryptionService().ensure_workspace_encryption(SESSION) is None


def test_missing_token_leaves_the_workspace_unwritten(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """An empty BAO_TOKEN would turn every stage into an opaque crypto failure
    AFTER the sandbox believed it was protected - so nothing is written."""
    root = _enable(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    monkeypatch.delenv(state_encryption.TOKEN_ENV, raising=False)

    assert StateEncryptionService().ensure_workspace_encryption(SESSION) is None
    assert not (workspace / GEN_ENCRYPTION_FILENAME).exists()
    assert not (workspace / MARKER_FILENAME).exists()


def test_missing_address_also_degrades(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _enable(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    monkeypatch.delenv(state_encryption.ADDR_ENV, raising=False)
    monkeypatch.delenv("OPENBAO_ADDR", raising=False)
    _set_storage(monkeypatch, VAULT_ADDR="")

    assert StateEncryptionService().ensure_workspace_encryption(SESSION) is None
    assert not (workspace / GEN_ENCRYPTION_FILENAME).exists()


def test_happy_path_writes_block_marker_gitignore_and_returns_two_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)

    overlay = StateEncryptionService().ensure_workspace_encryption(SESSION)

    assert overlay == {"BAO_TOKEN": TOKEN, "BAO_ADDR": ADDR}

    generated = (workspace / GEN_ENCRYPTION_FILENAME).read_text(encoding="utf-8")
    assert 'key_name            = "iacgenie-state-proj-42"' in generated
    assert f'address             = "{ADDR}"' in generated
    assert "enforced = true" in generated
    assert TOKEN not in generated  # the secret lives in the ENV, never on disk

    marker = json.loads((workspace / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker == {
        "enabled": True,
        "key_name": "iacgenie-state-proj-42",
        "transit_mount": "transit",
        "project_id": PROJECT,
        "algorithm": "aes_gcm",
        "key_length": 32,
        "enforced": True,
    }
    assert TOKEN not in json.dumps(marker)  # nor in the marker

    gitignore = (workspace / ".gitignore").read_text(encoding="utf-8")
    for entry in GITIGNORE_ENTRIES:
        assert entry in gitignore
    assert state_encryption.GITIGNORE_HEADER in gitignore


def test_project_attribution_follows_the_f21_resolver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable(monkeypatch, tmp_path)
    attributed = _make_workspace(root, "sess-with-meta", PROJECT)
    anonymous = _make_workspace(root, "sess-no-meta", None)
    service = StateEncryptionService()

    service.ensure_workspace_encryption("sess-with-meta")
    service.ensure_workspace_encryption("sess-no-meta")

    assert json.loads((attributed / MARKER_FILENAME).read_text(encoding="utf-8"))[
        "key_name"
    ] == "iacgenie-state-proj-42"
    assert json.loads((anonymous / MARKER_FILENAME).read_text(encoding="utf-8"))[
        "key_name"
    ] == "iacgenie-state-sess-no-meta"


def test_rerun_is_idempotent_and_heals_a_retargeted_mount(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    service = StateEncryptionService()

    service.ensure_workspace_encryption(SESSION)
    first = (workspace / ".gitignore").read_text(encoding="utf-8")
    service.ensure_workspace_encryption(SESSION)
    second = (workspace / ".gitignore").read_text(encoding="utf-8")

    assert first == second  # no churn, no duplicated lines
    assert second.count(GEN_ENCRYPTION_FILENAME) == 1
    assert sum(1 for line in second.splitlines() if line == MARKER_FILENAME) == 1

    # Somebody moves the mount: the next stage regenerates the block.
    monkeypatch.setenv(state_encryption.TRANSIT_MOUNT_ENV, "kms-state")
    service.ensure_workspace_encryption(SESSION)
    regenerated = (workspace / GEN_ENCRYPTION_FILENAME).read_text(encoding="utf-8")
    assert 'transit_engine_path = "/kms-state"' in regenerated
    assert json.loads((workspace / MARKER_FILENAME).read_text(encoding="utf-8"))[
        "transit_mount"
    ] == "kms-state"
    assert (workspace / ".gitignore").read_text(encoding="utf-8") == second


def test_existing_gitignore_keeps_its_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable(monkeypatch, tmp_path)
    workspace = _make_workspace(root, SESSION, PROJECT)
    (workspace / ".gitignore").write_text(".terraform/\n*.tfvars\n", encoding="utf-8")

    StateEncryptionService().ensure_workspace_encryption(SESSION)

    lines = (workspace / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines[0] == ".terraform/"
    assert "*.tfvars" in lines
    for entry in GITIGNORE_ENTRIES:
        assert entry in lines


# ---------------------------------------------------------------------------
# OpenBao transport (scripted - no network)
# ---------------------------------------------------------------------------


class ScriptedBao:
    """Stand-in for :func:`_bao_request`: replays canned answers, records calls.

    Failures may be keyed by a bare path fragment (matches ANY verb) or by a
    ``(METHOD, fragment)`` pair - the pair matters when only one half of a
    create-then-read-back sequence is supposed to fail, exactly like the real
    "path already in use" answer.
    """

    def __init__(
        self,
        *,
        mount_answer: Optional[dict] = None,
        mounts: Optional[dict] = None,
        key_infos: Optional[Dict[str, dict]] = None,
        failures: Optional[Dict[Any, BaoError]] = None,
    ) -> None:
        self.mount_answer = mount_answer if mount_answer is not None else {"success": True}
        self.mounts = mounts if mounts is not None else {"transit": {"type": "transit"}}
        self.key_infos = key_infos or {}
        self.failures = failures or {}
        self.calls: List[tuple] = []

    def __call__(
        self,
        method: str,
        path: str,
        *,
        addr: str,
        token: str,
        payload: Optional[dict] = None,
        timeout: float = 10.0,
    ) -> dict:
        verb = method.upper()
        self.calls.append((verb, path, payload))
        for key, error in self.failures.items():
            wanted_method, fragment = key if isinstance(key, tuple) else (None, key)
            if fragment in path and (wanted_method is None or wanted_method == verb):
                raise error
        upper = path.upper()
        if upper.startswith("/SYS/MOUNTS/"):
            return dict(self.mount_answer)
        if upper == "/SYS/MOUNTS":
            return {"data": {f"{name}/": meta for name, meta in self.mounts.items()}}
        if "/ROTATE" in upper:
            return {"success": True}
        name = path.rsplit("/", 1)[-1]
        return self.key_infos.get(name, {"data": {"latest_version": 1}})


class FakeAdapter:
    """Just enough SQL surface for the ``project_state_encryption`` statements."""

    def __init__(
        self,
        rows: Optional[List[Any]] = None,
        project_ids: Optional[List[str]] = None,
    ) -> None:
        self.rows = rows if rows is not None else []
        self.project_ids = project_ids if project_ids is not None else [PROJECT]
        self.statements: List[tuple] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        self.statements.append((sql.strip().split()[0], dict(params or {})))
        if sql.strip().upper().startswith("SELECT ID FROM PROJECTS"):
            return [(pid,) for pid in self.project_ids]
        return list(self.rows)

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return await self.execute_query(sql, params)


@pytest.fixture
def bao(monkeypatch: pytest.MonkeyPatch) -> ScriptedBao:
    scripted = ScriptedBao()
    monkeypatch.setattr(state_encryption, "_bao_request", scripted)
    return scripted


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> FakeAdapter:
    fake = FakeAdapter()
    monkeypatch.setattr(state_encryption, "_adapter", lambda: fake)
    return fake


def test_mount_creation_is_attempted_first(bao: ScriptedBao, adapter: FakeAdapter):
    assert asyncio.run(StateEncryptionService().provision([PROJECT])) is True

    assert bao.calls[0] == ("POST", "/sys/mounts/transit", {"type": "transit"})
    assert any(verb == "INSERT" for verb, _ in adapter.statements)


def test_an_existing_transit_mount_is_tolerated(monkeypatch: pytest.MonkeyPatch):
    """Second provisioning run: the mount POST says "already in use"."""
    scripted = ScriptedBao(
        failures={"/sys/mounts/transit": BaoError("OpenBao answered 400: path already in use")}
    )
    monkeypatch.setattr(state_encryption, "_bao_request", scripted)
    monkeypatch.setattr(state_encryption, "_adapter", lambda: FakeAdapter())

    assert asyncio.run(StateEncryptionService().ensure_transit_mount()) is True
    assert ("GET", "/sys/mounts", None) in scripted.calls


def test_a_permission_denied_mount_post_still_verifies_through_the_listing(
    monkeypatch: pytest.MonkeyPatch,
):
    """MEASURED behaviour: OpenBao 2.6 answers 403 (not "already in use") when a
    least-privilege principal posts to an existing mount. Denying outright would
    brick provisioning for exactly the policy this feature ships."""
    scripted = ScriptedBao(
        failures={"/sys/mounts/transit": BaoError("OpenBao POST /sys/mounts/transit answered 403: permission denied")}
    )
    monkeypatch.setattr(state_encryption, "_bao_request", scripted)
    monkeypatch.setattr(state_encryption, "_adapter", lambda: FakeAdapter())

    assert asyncio.run(StateEncryptionService().ensure_transit_mount()) is True


def test_a_foreign_occupant_of_the_mount_path_is_refused(monkeypatch: pytest.MonkeyPatch):
    scripted = ScriptedBao(
        mounts={"transit": {"type": "kv"}},
        failures={"/sys/mounts/transit": BaoError("OpenBao answered 400: path already in use")},
    )
    monkeypatch.setattr(state_encryption, "_bao_request", scripted)
    monkeypatch.setattr(state_encryption, "_adapter", lambda: FakeAdapter())

    assert asyncio.run(StateEncryptionService().ensure_transit_mount()) is False


def test_key_creation_adopts_an_existing_key_and_syncs_its_version(
    monkeypatch: pytest.MonkeyPatch,
):
    scripted = ScriptedBao(
        key_infos={"iacgenie-state-proj-42": {"data": {"latest_version": 4}}},
        failures={
            ("POST", "/transit/keys/iacgenie-state-proj-42"): BaoError(
                "OpenBao answered 400: path already in use at transit/"
            )
        },
    )
    monkeypatch.setattr(state_encryption, "_bao_request", scripted)
    adapter = FakeAdapter()
    monkeypatch.setattr(state_encryption, "_adapter", lambda: adapter)

    assert asyncio.run(StateEncryptionService().ensure_key(PROJECT)) is True

    posted = [payload for _method, _path, payload in scripted.calls if payload]
    assert {"type": "aes256-gcm96"} in posted  # the type OpenBao really accepts
    inserts = [params for verb, params in adapter.statements if verb == "INSERT"]
    assert inserts[-1]["latest_key_version"] == 4  # synced from OpenBao, not guessed


def test_rotation_bumps_the_cached_version_and_stamps_rotated_at(
    bao: ScriptedBao, adapter: FakeAdapter, monkeypatch: pytest.MonkeyPatch
):
    bao.key_infos = {"iacgenie-state-proj-42": {"data": {"latest_version": 7}}}

    assert asyncio.run(StateEncryptionService().rotate_key(PROJECT)) is True

    assert ("POST", "/transit/keys/iacgenie-state-proj-42/rotate", None) in bao.calls
    inserts = [params for verb, params in adapter.statements if verb == "INSERT"]
    assert inserts[-1]["latest_key_version"] == 7


def test_rotation_statement_forces_the_timestamp():
    """``rotated_at`` is stamped by the DATABASE, so a replay cannot age it."""
    assert "rotated_at = CURRENT_TIMESTAMP" in state_encryption._ROTATE_ROW_SQL
    assert "ON CONFLICT (project_id) DO UPDATE" in state_encryption._ROTATE_ROW_SQL


def test_an_openbao_outage_is_reported_as_failure_not_success(monkeypatch: pytest.MonkeyPatch):
    def unreachable(method, path, **kwargs):
        raise BaoError("OpenBao unreachable: connection refused")

    monkeypatch.setattr(state_encryption, "_bao_request", unreachable)
    adapter = FakeAdapter()
    monkeypatch.setattr(state_encryption, "_adapter", lambda: adapter)

    service = StateEncryptionService()
    assert asyncio.run(service.ensure_transit_mount()) is False
    assert asyncio.run(service.provision([PROJECT])) is False
    assert asyncio.run(service.ensure_key(PROJECT)) is False
    assert asyncio.run(service.rotate_key(PROJECT)) is False
    assert adapter.statements == []  # no row is promised when nothing was proven


def test_provision_without_ids_touches_every_project(
    bao: ScriptedBao, monkeypatch: pytest.MonkeyPatch
):
    adapter = FakeAdapter(project_ids=["proj-1", "proj-2"])
    monkeypatch.setattr(state_encryption, "_adapter", lambda: adapter)

    assert asyncio.run(StateEncryptionService().provision()) is True

    inserts = [params for verb, params in adapter.statements if verb == "INSERT"]
    assert [params["project_id"] for params in inserts] == ["proj-1", "proj-2"]


def test_no_database_means_no_claimed_persistence(monkeypatch: pytest.MonkeyPatch):
    scripted = ScriptedBao()
    monkeypatch.setattr(state_encryption, "_bao_request", scripted)
    monkeypatch.setattr(state_encryption, "_adapter", lambda: None)

    service = StateEncryptionService()
    assert asyncio.run(service.get_project_setting(PROJECT)) == {}
    assert asyncio.run(service.list_encryption()) == []
    assert asyncio.run(service.describe_encryption(PROJECT)) is None
    # The key WAS created in OpenBao; only the bookkeeping is missing.
    assert asyncio.run(service.ensure_key(PROJECT)) is False


def test_row_views_normalise_driver_shapes():
    positional = (
        PROJECT,
        True,
        "transit",
        "iacgenie-state-proj-42",
        32,
        "aes_gcm",
        True,
        3,
        "2026-12-10T00:00:00",
        None,
        None,
        "Web stack",
    )
    view = state_encryption._encryption_view(
        state_encryption._row_to_dict(positional, state_encryption._LIST_COLUMNS)
    )

    assert view["project_id"] == PROJECT
    assert view["name"] == "Web stack"
    assert view["enabled"] is True
    assert view["latest_key_version"] == 3
    assert view["key_name"] == "iacgenie-state-proj-42"


def test_describe_probes_openbao_live_and_reports_the_authoritative_version(
    bao: ScriptedBao, adapter: FakeAdapter
):
    adapter.rows = [
        (
            PROJECT,
            True,
            "transit",
            "iacgenie-state-proj-42",
            32,
            "aes_gcm",
            True,
            1,  # stale cache on purpose
            None,
            None,
            None,
        )
    ]
    bao.key_infos = {"iacgenie-state-proj-42": {"data": {"latest_version": 5}}}

    description = asyncio.run(StateEncryptionService().describe_encryption(PROJECT))

    assert description is not None
    assert description["openbao_reachable"] is True
    assert description["key_exists"] is True
    assert description["latest_key_version"] == 5  # OpenBao wins over the cache
    assert description["transit_path"] == "/transit"
    assert description["key_name"] == "iacgenie-state-proj-42"


def test_an_unreachable_openbao_reads_as_unverified_never_as_healthy(
    monkeypatch: pytest.MonkeyPatch,
):
    def unreachable(method, path, **kwargs):
        raise BaoError("OpenBao unreachable")

    monkeypatch.setattr(state_encryption, "_bao_request", unreachable)
    adapter = FakeAdapter(
        rows=[(PROJECT, True, "transit", "iacgenie-state-proj-42", 32, "aes_gcm", True, 2, None, None, None)]
    )
    monkeypatch.setattr(state_encryption, "_adapter", lambda: adapter)

    description = asyncio.run(StateEncryptionService().describe_encryption(PROJECT))

    assert description is not None
    assert description["openbao_reachable"] is False
    assert description["key_exists"] is False


def test_set_project_setting_round_trips(monkeypatch: pytest.MonkeyPatch):
    adapter = FakeAdapter(
        rows=[(PROJECT, False, "transit", "iacgenie-state-proj-42", 32, "aes_gcm", False, 1, None, None, None)]
    )
    monkeypatch.setattr(state_encryption, "_adapter", lambda: adapter)

    row = asyncio.run(
        StateEncryptionService().set_project_setting(PROJECT, enabled=False, enforced=False)
    )

    assert row["project_id"] == PROJECT
    assert row["enabled"] is False
    assert any(verb == "INSERT" for verb, _ in adapter.statements)


def test_bao_request_builds_urls_headers_and_surfaces_errors(monkeypatch: pytest.MonkeyPatch):
    """Transport-level contract: /v1 prefix, token in a HEADER, BaoError on 4xx."""
    import io
    import urllib.error

    captured: Dict[str, Any] = {}

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.headers)
        captured["method"] = request.method
        captured["timeout"] = timeout
        return FakeResponse(json.dumps({"data": {"latest_version": 9}}).encode())

    monkeypatch.setattr(state_encryption.urllib.request, "urlopen", fake_urlopen)

    answer = state_encryption._bao_request(
        "get", "transit/keys/k", addr=f"{ADDR}/", token=TOKEN, timeout=3.5
    )

    assert answer == {"data": {"latest_version": 9}}
    assert captured["url"] == f"{ADDR}/v1/transit/keys/k"  # no //v1, single slash
    assert captured["method"] == "GET"
    assert captured["timeout"] == 3.5
    sent = {str(key).lower(): value for key, value in captured["headers"].items()}
    assert sent["x-vault-token"] == TOKEN  # header casing normalised by urllib
    assert state_encryption._latest_key_version(answer) == 9

    def boom(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 403, "denied", {}, None  # type: ignore[arg-type]
        )

    monkeypatch.setattr(state_encryption.urllib.request, "urlopen", boom)
    with pytest.raises(BaoError) as caught:
        state_encryption._bao_request("POST", "/transit/keys/k", addr=ADDR, token=TOKEN)

    assert "403" in str(caught.value)
    assert TOKEN not in str(caught.value)  # the message never leaks the credential


# ---------------------------------------------------------------------------
# Runner-hook integration (the F2.1/F2.2 merge)
# ---------------------------------------------------------------------------


def _enable_both(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = _enable(monkeypatch, tmp_path)
    monkeypatch.setenv(state_backend.ENABLED_ENV, "true")
    monkeypatch.setenv(state_backend.ENDPOINT_ENV, "http://minio:9000")
    config = state_backend._storage()
    for name, value in {
        "MINIO_STATE_BUCKET": "state",
        "MINIO_REGION": "us-east-1",
        "MINIO_ACCESS_KEY": "minio-access",
        "MINIO_SECRET_KEY": "minio-secret",
    }.items():
        monkeypatch.setattr(type(config), name, value, raising=False)
        monkeypatch.setattr(config, name, value, raising=False)
    return root


def test_installed_hook_merges_the_encryption_overlay_over_the_minio_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_both(monkeypatch, tmp_path)
    _make_workspace(root, SESSION, PROJECT)
    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", None)

    assert state_backend.install_runner_hook() is True
    overlay = tofu_runner.CHILD_ENV_HOOK(SESSION)

    assert overlay is not None
    assert overlay["AWS_ACCESS_KEY_ID"] == "minio-access"  # F2.1 intact
    assert overlay["BAO_TOKEN"] == TOKEN                   # F2.2 added
    assert overlay["BAO_ADDR"] == ADDR


def test_disabling_encryption_leaves_the_f21_overlay_byte_identical(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_both(monkeypatch, tmp_path)
    _make_workspace(root, SESSION, PROJECT)
    monkeypatch.setenv(state_encryption.ENABLED_ENV, "false")
    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", None)
    state_backend.install_runner_hook()

    overlay = tofu_runner.CHILD_ENV_HOOK(SESSION)

    assert overlay == {
        "AWS_ACCESS_KEY_ID": "minio-access",
        "AWS_SECRET_ACCESS_KEY": "minio-secret",
        "AWS_REGION": "us-east-1",
    }
    assert "BAO_TOKEN" not in (overlay or {})


def test_a_broken_encryption_half_cannot_cost_the_remote_state_half(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable_both(monkeypatch, tmp_path)
    _make_workspace(root, SESSION, PROJECT)
    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", None)
    state_backend.install_runner_hook()

    def explode(sid: str) -> None:
        raise OSError("vault socket on fire")

    monkeypatch.setattr(
        StateEncryptionService, "ensure_workspace_encryption", explode
    )

    overlay = tofu_runner.CHILD_ENV_HOOK(SESSION)

    assert overlay is not None
    assert overlay["AWS_ACCESS_KEY_ID"] == "minio-access"
    assert "BAO_TOKEN" not in overlay


def test_child_env_delivers_the_pair_to_the_tofu_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _enable(monkeypatch, tmp_path)
    _make_workspace(root, SESSION, PROJECT)
    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", None)
    state_backend.install_runner_hook()

    runner = tofu_runner.TofuRunner(workspace_root=str(root), mode="inline")
    env = runner._child_env(None, SESSION)

    assert env["BAO_TOKEN"] == TOKEN
    assert env["BAO_ADDR"] == ADDR
    # VFY-4.1 untouched: the ambient token never leaks outside the hook channel.
    monkeypatch.setenv("BAO_TOKEN", "ambient-must-not-survive")
    runner2 = tofu_runner.TofuRunner(workspace_root=str(root), mode="inline")
    monkeypatch.setattr(tofu_runner, "CHILD_ENV_HOOK", None)
    assert "BAO_TOKEN" not in runner2._child_env(None, SESSION)
