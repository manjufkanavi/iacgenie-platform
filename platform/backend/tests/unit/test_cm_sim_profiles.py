# SPDX-License-Identifier: MPL-2.0
"""t_fe8cd304 - services/cm_sim_profiles.py unit tests (no DB, no docker).

The DB seam is doubled exactly like ``tests/unit/test_cm_stage_agent.py``: a
fake ``db.db_provider`` module is injected into ``sys.modules`` so
``resolve_policy``'s lazy import finds it without any database. Teardown's
subprocess leg is doubled with a recording fake ``subprocess.run``.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_sim_profiles.py -q
"""

import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from services import cm_sim_profiles as m  # noqa: E402


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeAdapter:
    """Understands ``get_project`` and records every call."""

    def __init__(self, row: Optional[Dict[str, Any]] = None) -> None:
        self.row = row
        self.calls: List[Any] = []

    async def get_project(self, project_id: str) -> Optional[Dict[str, Any]]:
        self.calls.append(project_id)
        return self.row


def install_fake_db(monkeypatch, adapter: Any) -> None:
    """Inject a fake ``db.db_provider`` so the lazy import resolves to it."""
    db_pkg = ModuleType("db")
    provider_mod = ModuleType("db.db_provider")
    provider_mod.db_provider = SimpleNamespace(adapter=adapter)  # type: ignore[attr-defined]
    db_pkg.db_provider = provider_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "db", db_pkg)
    monkeypatch.setitem(sys.modules, "db.db_provider", provider_mod)


def make_policy(**overrides: Any) -> m.CmSimPolicy:
    kwargs: Dict[str, Any] = {
        "project_id": "proj-1",
        "cm_tool": "ansible",
        "enabled": True,
        "profile": "container-native",
        "node_count": 2,
        "image": "ubuntu:24.04",
    }
    kwargs.update(overrides)
    return m.CmSimPolicy(**kwargs)


# ---------------------------------------------------------------------------
# Profile registry / metadata
# ---------------------------------------------------------------------------


def test_profiles_frozenset_exact():
    assert isinstance(m.PROFILES, frozenset)
    assert m.PROFILES == {"container-native", "tfstate-mirror", "plan-only"}


def test_profile_info_completeness_and_tiers():
    assert set(m.PROFILE_INFO) == set(m.PROFILES)
    for pid, info in m.PROFILE_INFO.items():
        assert info["id"] == pid
        assert info["label"]
        assert info["fidelity"] in {"high", "medium", "low"}
        assert info["description"]
        assert isinstance(info["mutates"], bool)
    # Exactly one mutating profile, and it is container-native.
    mutating = {pid for pid, i in m.PROFILE_INFO.items() if i["mutates"]}
    assert mutating == {"container-native"}
    tiers = {pid: i["fidelity"] for pid, i in m.PROFILE_INFO.items()}
    assert tiers == {"container-native": "high", "tfstate-mirror": "medium", "plan-only": "low"}


def test_default_image_by_tool():
    assert m.DEFAULT_IMAGE_BY_TOOL["ansible"] == "ubuntu:24.04"
    assert m.DEFAULT_IMAGE_BY_TOOL["chef"] == "chef/chef:latest"
    # Puppet needs SSH for Bolt targets: the image must be an sshd-bearing one.
    assert "ssh" in m.DEFAULT_IMAGE_BY_TOOL["puppet"]
    assert set(m.DEFAULT_IMAGE_BY_TOOL) == set(m.SUPPORTED_CM_TOOLS)


# ---------------------------------------------------------------------------
# resolve_policy
# ---------------------------------------------------------------------------


def test_resolve_policy_pre_migration_defaults(monkeypatch):
    """A row predating migration 057 lacks the columns -> disabled + defaults."""
    adapter = FakeAdapter({"id": "proj-old", "cm_tool": "chef"})
    install_fake_db(monkeypatch, adapter)

    policy = asyncio.run(m.resolve_policy("proj-old"))

    assert adapter.calls == ["proj-old"]
    assert policy.enabled is False
    assert policy.profile == "container-native"
    assert policy.cm_tool == "chef"
    assert policy.image == "chef/chef:latest"


def test_resolve_policy_reads_enabled_row(monkeypatch):
    adapter = FakeAdapter(
        {
            "id": "proj-x",
            "cm_tool": "puppet",
            "cm_sim_enabled": True,
            "cm_sim_profile": "tfstate-mirror",
        }
    )
    install_fake_db(monkeypatch, adapter)

    policy = asyncio.run(m.resolve_policy("proj-x"))

    assert policy.enabled is True
    assert policy.profile == "tfstate-mirror"
    assert policy.cm_tool == "puppet"
    assert policy.image == m.PUPPET_SSH_IMAGE


class RowLike:
    """Mimics a SQLAlchemy Row: column access via getattr, NOT a dict."""

    def __init__(self, **cols):
        self._cols = cols

    def __getattr__(self, name):
        try:
            return self._cols[name]
        except KeyError:
            raise AttributeError(name)


class SqlFakeAdapter:
    """Real-driver shape: exposes ``execute_query`` (raw SQL), like the
    production asyncpg adapter. The policy lookup MUST go through this path -
    ``get_project`` on the real adapter needs ``(user_id, project_id)`` and is
    not usable for a user-agnostic policy read."""

    def __init__(self, row: Optional[Dict[str, Any]]) -> None:
        self.row = row
        self.sql_calls: List[str] = []

    async def execute_query(self, sql: str, params: Dict[str, Any]):
        self.sql_calls.append(sql)
        if self.row is None:
            return []
        return [RowLike(**self.row)]

    # Present but WRONG signature on purpose - proves the resolver prefers the
    # raw-SQL path and never trips over the two-argument production getter.
    async def get_project(self, user_id, project_id):  # pragma: no cover
        raise AssertionError("resolver must not call get_project when execute_query works")


def test_resolve_policy_uses_raw_sql_path_like_production_adapter(monkeypatch):
    """Regression: the real adapter's get_project(user_id, project_id) cannot be
    called by a user-agnostic policy read; the resolver must use execute_query."""
    adapter = SqlFakeAdapter(
        {"id": "proj-live", "cm_tool": "ansible", "cm_sim_enabled": True,
         "cm_sim_profile": "container-native"}
    )
    install_fake_db(monkeypatch, adapter)

    policy = asyncio.run(m.resolve_policy("proj-live"))

    assert policy.enabled is True
    assert policy.cm_tool == "ansible"
    assert policy.profile == "container-native"
    assert any("SELECT" in s and "cm_sim_enabled" in s for s in adapter.sql_calls)


def test_resolve_policy_wrong_signature_get_project_fails_closed(monkeypatch):
    """An adapter whose only getter has the production two-arg signature must
    degrade to disabled (fail closed), never raise."""

    class TwoArgOnlyAdapter:
        async def get_project(self, user_id, project_id):  # pragma: no cover
            return {}

    install_fake_db(monkeypatch, TwoArgOnlyAdapter())
    policy = asyncio.run(m.resolve_policy("proj-any"))
    assert policy.enabled is False


def test_resolve_policy_rejects_invalid_profile(monkeypatch):
    adapter = FakeAdapter(
        {
            "id": "proj-bad",
            "cm_tool": "ansible",
            "cm_sim_enabled": True,
            "cm_sim_profile": "container_native",  # typo the CHECK should have caught
        }
    )
    install_fake_db(monkeypatch, adapter)

    with pytest.raises(ValueError, match="invalid cm_sim_profile"):
        asyncio.run(m.resolve_policy("proj-bad"))


def test_resolve_policy_db_fault_falls_back_to_disabled(monkeypatch):
    class BrokenAdapter:
        async def get_project(self, project_id: str):
            raise RuntimeError("db down")

    install_fake_db(monkeypatch, BrokenAdapter())

    policy = asyncio.run(m.resolve_policy("proj-any"))
    assert policy.enabled is False
    assert policy.profile == "container-native"


def test_resolve_policy_requires_project_id(monkeypatch):
    install_fake_db(monkeypatch, FakeAdapter(None))
    with pytest.raises(ValueError):
        asyncio.run(m.resolve_policy("  "))


# ---------------------------------------------------------------------------
# materialize_targets
# ---------------------------------------------------------------------------


def test_materialize_targets_naming_labels_and_shape():
    policy = make_policy(cm_tool="ansible", node_count=3, image=None)
    targets = m.materialize_targets("sess-abc", policy)

    assert len(targets) == 3
    assert [t.name for t in targets] == [
        "iacgenie-sandbox-sess-abc-0",
        "iacgenie-sandbox-sess-abc-1",
        "iacgenie-sandbox-sess-abc-2",
    ]
    for t in targets:
        assert t.tool == "ansible"
        assert t.role == "node"
        assert t.image == "ubuntu:24.04"  # DEFAULT_IMAGE_BY_TOOL fallback
        assert t.labels == {"iacgenie-session": "sess-abc", "iacgenie-role": "node"}


def test_materialize_targets_count_bounds():
    policy = make_policy(node_count=1)
    assert len(m.materialize_targets("s1", policy, count=1)) == 1
    assert len(m.materialize_targets("s1", policy, count=10)) == 10
    with pytest.raises(ValueError):
        m.materialize_targets("s1", policy, count=0)
    with pytest.raises(ValueError):
        m.materialize_targets("s1", policy, count=11)


def test_materialize_targets_rejects_unsafe_session_and_tool():
    with pytest.raises(ValueError):
        m.materialize_targets("../escape", make_policy())
    with pytest.raises(ValueError):
        m.materialize_targets("s1", make_policy(cm_tool="saltstack"))


def test_materialize_targets_deterministic():
    policy = make_policy(cm_tool="chef", node_count=2)
    first = m.materialize_targets("sess-d", policy)
    second = m.materialize_targets("sess-d", policy)
    assert first == second


# ---------------------------------------------------------------------------
# render_inventory
# ---------------------------------------------------------------------------


def test_render_inventory_ansible_ini():
    policy = make_policy(cm_tool="ansible")
    targets = m.materialize_targets("sess-a", policy, count=2)
    content = m.render_inventory(policy, targets)

    lines = content.splitlines()
    assert lines[0] == "[managed]"
    host_lines = [ln for ln in lines if ln.startswith("iacgenie-sandbox-")]
    assert len(host_lines) == 2
    for ln in host_lines:
        name, _, var = ln.partition(" ")
        assert var == "ansible_connection=docker"
        assert name.startswith("iacgenie-sandbox-sess-a-")
    assert content.endswith("\n")


def test_render_inventory_chef_attributes_json():
    policy = make_policy(cm_tool="chef", profile="tfstate-mirror")
    targets = m.materialize_targets("sess-c", policy, count=2)
    content = m.render_inventory(policy, targets)

    parsed = json.loads(content)  # must round-trip as JSON
    assert parsed["run_list"] == []
    nodes = parsed["iacgenie"]["nodes"]
    assert [n["name"] for n in nodes] == [t.name for t in targets]
    assert parsed["iacgenie"]["profile"] == "tfstate-mirror"
    assert parsed["iacgenie"]["cm_tool"] == "chef"


def test_render_inventory_puppet_bolt_yaml():
    policy = make_policy(cm_tool="puppet")
    targets = m.materialize_targets("sess-p", policy, count=2)
    content = m.render_inventory(policy, targets)

    # Structure assertions without a YAML dependency.
    assert "nodes:" in content
    assert f"uri: localhost:{m.PUPPET_SSH_PORT_BASE}" in content
    assert f"uri: localhost:{m.PUPPET_SSH_PORT_BASE + 1}" in content
    assert content.count("transport: ssh") == 3  # two nodes + the group
    assert f"- name: {m.PUPPET_GROUP}" in content
    for t in targets:
        assert f"- {t.name}" in content


def test_render_inventory_hosts_extra_appended():
    policy = make_policy(cm_tool="ansible")
    targets = m.materialize_targets("sess-e", policy, count=1)
    content = m.render_inventory(policy, targets, hosts_extra=["db-primary"])
    assert "db-primary ansible_connection=docker" in content


def test_render_inventory_fail_closed():
    policy = make_policy()
    with pytest.raises(ValueError):
        m.render_inventory(policy, [])  # empty target list
    with pytest.raises(ValueError):
        m.render_inventory(make_policy(cm_tool="terraform"), m.materialize_targets("s", make_policy()))
    with pytest.raises(ValueError):
        m.render_inventory(policy, m.materialize_targets("s", policy), hosts_extra=["bad host"])


# ---------------------------------------------------------------------------
# apply_guard
# ---------------------------------------------------------------------------


def test_apply_guard_refuses_disabled_policy():
    policy = make_policy(enabled=False)
    with pytest.raises(m.SimPolicyRefused, match="disabled"):
        m.apply_guard("s1", policy, "verify")


def test_apply_guard_refuses_converge_under_non_mutating_profiles():
    for profile in ("tfstate-mirror", "plan-only"):
        with pytest.raises(m.SimPolicyRefused, match="refusing to converge"):
            m.apply_guard("s1", make_policy(profile=profile), "converge")


def test_apply_guard_allows_converge_only_under_container_native():
    m.apply_guard("s1", make_policy(profile="container-native"), "converge")  # no raise


def test_apply_guard_allows_verify_and_preview_under_all_enabled_profiles():
    for profile in sorted(m.PROFILES):
        for operation in ("verify", "preview"):
            m.apply_guard("s1", make_policy(profile=profile), operation)  # no raise


def test_apply_guard_refuses_unknown_operation_and_profile():
    with pytest.raises(m.SimPolicyRefused, match="unknown cm sim operation"):
        m.apply_guard("s1", make_policy(), "destroy-everything")
    with pytest.raises(m.SimPolicyRefused, match="unknown cm sim profile"):
        m.apply_guard("s1", make_policy(profile="mystery"), "verify")


# ---------------------------------------------------------------------------
# teardown_targets
# ---------------------------------------------------------------------------


def _fake_run(responses: Dict[str, SimpleNamespace]):
    calls: List[List[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        kind = argv[1]  # 'ps' or 'rm'
        return responses[kind]

    return run, calls


def test_teardown_removes_labelled_containers(monkeypatch):
    responses = {
        "ps": SimpleNamespace(returncode=0, stdout="cid1\ncid2\n", stderr=""),
        "rm": SimpleNamespace(returncode=0, stdout="cid1\ncid2\n", stderr=""),
    }
    run, calls = _fake_run(responses)
    monkeypatch.setattr(m, "_docker_binary", lambda: "/usr/bin/docker")
    monkeypatch.setattr(m.subprocess, "run", run)

    removed = asyncio.run(m.teardown_targets("sess-t"))

    assert removed == 2
    assert calls[0][:4] == ["/usr/bin/docker", "ps", "-aq", "--filter"]
    assert calls[0][4] == "label=iacgenie-session=sess-t"
    assert calls[1][:3] == ["/usr/bin/docker", "rm", "-f"]
    assert calls[1][3:] == ["cid1", "cid2"]


def test_teardown_no_matches_returns_zero(monkeypatch):
    run, _ = _fake_run(
        {"ps": SimpleNamespace(returncode=0, stdout="", stderr=""), "rm": SimpleNamespace(returncode=0, stdout="", stderr="")}
    )
    monkeypatch.setattr(m, "_docker_binary", lambda: "/usr/bin/docker")
    monkeypatch.setattr(m.subprocess, "run", run)
    assert asyncio.run(m.teardown_targets("sess-empty")) == 0


def test_teardown_swallows_faults(monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("docker daemon gone")

    monkeypatch.setattr(m, "_docker_binary", lambda: "/usr/bin/docker")
    monkeypatch.setattr(m.subprocess, "run", boom)
    assert asyncio.run(m.teardown_targets("sess-f")) == 0


def test_teardown_missing_docker_binary(monkeypatch):
    monkeypatch.setattr(m, "_docker_binary", lambda: None)
    assert asyncio.run(m.teardown_targets("sess-nod")) == 0


# ---------------------------------------------------------------------------
# build_sim_report
# ---------------------------------------------------------------------------


def test_build_sim_report_shape():
    policy = make_policy(profile="tfstate-mirror", enabled=True, node_count=3)
    results = [{"target": "iacgenie-sandbox-s-0", "status": "ok", "exit_code": 0}]
    report = m.build_sim_report(policy, results)

    assert report["schema_version"] == 1
    assert report["generator"] == "services.cm_sim_profiles"
    assert report["project_id"] == "proj-1"
    assert report["profile"] == "tfstate-mirror"
    assert report["fidelity"] == "medium"
    assert report["mutates"] is False
    assert report["enabled"] is True
    assert report["node_count"] == 3
    assert report["results"] == results
    # Honest-report contract: deterministic, no timestamp embedded.
    again = m.build_sim_report(policy, results)
    assert report == again


def test_build_sim_report_rejects_non_mapping_results():
    with pytest.raises(ValueError):
        m.build_sim_report(make_policy(), ["not-a-mapping"])