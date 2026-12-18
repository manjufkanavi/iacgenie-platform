# SPDX-License-Identifier: MPL-2.0
"""Card P1.2 unit tests: services/component_validator.py.

Offline by design: ToolLauncher is replaced by a scripted fake (argv capture +
queued outcomes / ToolMissing raises), images are injected explicitly so no
docker probe ever runs.
"""

import pytest

from services.component_validator import validate_component, _namespaced_rel
from services.gates.executors import CommandOutcome
from services.gates.launcher import ToolMissing

IMAGES = {
    "ansible": "iacgenie-runner-cm-ansible:1.0.0",
    "chef": "iacgenie-runner-cm-chef:1.0.0",
    "puppet": "iacgenie-runner-cm-puppet:1.0.0",
}


def outcome(exit_code=0, stdout="", stderr="", error=None):
    return CommandOutcome(argv=["x"], exit_code=exit_code, stdout=stdout,
                          stderr=stderr, duration_ms=5, error=error)


class ScriptedLauncher:
    """Replaces ToolLauncher: records launches, replays queued outcomes."""

    def __init__(self, scripted):
        # scripted: list of ("ok", outcome) | ("missing", reason)
        self.scripted = list(scripted)
        self.calls = []  # dicts {tool, image, argv, timeout_s}

    def __call__(self, workspace, *, allow_local=True, policies=None):
        self.bound_workspace = workspace
        self.allow_local = allow_local
        return self

    def launch(self, *, tool, image, argv, timeout_s, **kwargs):
        self.calls.append({"tool": tool, "image": image, "argv": list(argv),
                           "timeout_s": timeout_s})
        if not self.scripted:
            raise AssertionError(f"unexpected extra launch for tool={tool}")
        kind, payload = self.scripted.pop(0)
        if kind == "missing":
            raise ToolMissing(payload)
        return payload


@pytest.fixture
def patch_launcher(monkeypatch):
    def _patch(scripted):
        sl = ScriptedLauncher(scripted)
        import services.gates.launcher as launcher_mod

        monkeypatch.setattr(launcher_mod, "ToolLauncher", sl)
        return sl

    return _patch


def make_ws(tmp_path, relfiles):
    ws = tmp_path / "session-ws"
    for rel, content in relfiles.items():
        fp = ws / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
    return ws


PLAYBOOK = "---\n- hosts: all\n  tasks:\n    - name: ok\n      ansible.builtin.debug:\n        msg: hi\n"


# ---------------------------------------------------------------------------
# ansible lane
# ---------------------------------------------------------------------------


def test_ansible_lint_first_argv_and_pass(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    sl = patch_launcher([("ok", outcome(0, stdout="Playbook OK"))])
    res = validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg",
                             images=IMAGES)
    assert res.verdict == "pass"
    assert res.mode == "ansible-lint"
    assert res.tool == "ansible" and res.component_id == "webcfg"
    assert res.namespace == "cm/webcfg"
    call = sl.calls[0]
    assert call["tool"] == "ansible-lint"
    assert call["image"] == IMAGES["ansible"]
    assert call["argv"][:4] == ["ansible-lint", "--offline", "-v",
                                "{WS}/cm/webcfg/site.yml"]


def test_ansible_degrades_on_tool_missing_for_lint(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    sl = patch_launcher([
        ("missing", "runner image not found locally"),
        ("ok", outcome(0)),
    ])
    res = validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg",
                             images=IMAGES)
    assert res.verdict == "pass"
    assert res.mode == "syntax-check-fallback"
    assert sl.calls[1]["tool"] == "ansible-playbook"
    assert sl.calls[1]["argv"][:3] == ["ansible-playbook", "--syntax-check",
                                       "{WS}/cm/webcfg/site.yml"]


def test_ansible_degrades_on_exit_127_missing_binary(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    sl = patch_launcher([
        ("ok", outcome(127, stderr="ansible-lint: command not found")),
        ("ok", outcome(0)),
    ])
    res = validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg",
                             images=IMAGES)
    assert res.verdict == "pass" and res.mode == "syntax-check-fallback"
    assert len(sl.calls) == 2


def test_ansible_both_absent_skips_with_warning(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    patch_launcher([
        ("missing", "docker unavailable and/or image 'iacgenie-runner-cm-ansible:1.0.0' not present"),
        ("missing", "binary 'ansible-playbook' not on the controller PATH either"),
    ])
    res = validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg",
                             images=IMAGES)
    assert res.verdict == "skip"
    assert res.warning and "unavailable" in res.warning


def test_ansible_fail_diagnostics_namespaced_and_attributed(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    bad = ("[WARNING]: error while parsing\n"
           "/workspace/cm/webcfg/site.yml:3: unexpected mapping entry\n")
    patch_launcher([("ok", outcome(2, stdout=bad))])
    res = validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg",
                             images=IMAGES)
    assert res.verdict == "fail"
    files = [d["file"] for d in res.diagnostics]
    assert "cm/webcfg/site.yml" in files
    assert any("[ansible:webcfg]" in d["message"] for d in res.diagnostics)
    assert any(d["line"] == 3 for d in res.diagnostics if d["file"])


def test_ansible_spawn_error_is_error_verdict(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    patch_launcher([("ok", outcome(None, error="spawn failed: boom"))])
    res = validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg",
                             images=IMAGES)
    assert res.verdict == "error"
    assert res.exit_code is None
    assert "inconclusive" in (res.warning or "")


def test_ansible_playbook_cap_ten(tmp_path, patch_launcher):
    files = {}
    for i in range(12):
        files[f"cm/big/pb{i}.yml"] = PLAYBOOK
    ws = make_ws(tmp_path, files)
    sl = patch_launcher([("ok", outcome(0))])
    validate_component(ws, {"id": "big", "tool": "ansible"}, "cm/big", images=IMAGES)
    argv = sl.calls[0]["argv"]
    targets = [a for a in argv if a.startswith("{WS}/")]
    assert len(targets) == 10


def test_ansible_non_playbook_yaml_is_not_checked(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/cfg/vars.yml": "foo: bar\n"})
    patch_launcher([])  # NO launches allowed
    res = validate_component(ws, {"id": "cfg", "tool": "ansible"}, "cm/cfg",
                             images=IMAGES)
    assert res.verdict == "skip"
    assert "no Ansible playbooks" in (res.warning or "")


# ---------------------------------------------------------------------------
# chef lane
# ---------------------------------------------------------------------------


def test_chef_cookstyle_primary(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/app/cookbooks/default/recipes/default.rb":
                            "package 'nginx' do\n  action :install\nend\n"})
    sl = patch_launcher([("ok", outcome(0, stdout="1 file inspected, no offenses detected"))])
    res = validate_component(ws, {"id": "app", "tool": "chef"}, "cm/app", images=IMAGES)
    assert res.verdict == "pass" and res.mode == "cookstyle"
    assert sl.calls[0]["tool"] == "cookstyle"
    assert sl.calls[0]["argv"][0] == "cookstyle"
    assert sl.calls[0]["argv"][1] == "{WS}/cm/app/cookbooks/default/recipes/default.rb"


def test_chef_falls_back_to_ruby_c_per_file(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {
        "cm/app/a.rb": "x = 1\n",
        "cm/app/b.rb": "y = 2\n",
    })
    sl = patch_launcher([
        ("ok", outcome(127, stderr="cookstyle: command not found")),
        ("ok", outcome(0, stdout="Syntax OK")),
        ("ok", outcome(0, stdout="Syntax OK")),
    ])
    res = validate_component(ws, {"id": "app", "tool": "chef"}, "cm/app", images=IMAGES)
    assert res.verdict == "pass"
    assert res.mode == "ruby-c-syntax-only"
    assert "syntax check only" in (res.warning or "")
    ruby_calls = [c for c in sl.calls if c["tool"] == "ruby"]
    assert len(ruby_calls) == 2
    assert ruby_calls[0]["argv"] == ["ruby", "-c", "{WS}/cm/app/a.rb"]


def test_chef_ruby_syntax_error_fails(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/app/bad.rb": "def broken(\n"})
    patch_launcher([
        ("missing", "no cookstyle anywhere"),
        ("ok", outcome(1, stdout="cm/app/bad.rb:1: syntax error found")),
    ])
    res = validate_component(ws, {"id": "app", "tool": "chef"}, "cm/app", images=IMAGES)
    assert res.verdict == "fail"
    assert res.mode == "ruby-c-syntax-only"
    assert any(d["file"] == "cm/app/bad.rb" for d in res.diagnostics)


def test_chef_ruby_c_cap_twenty(tmp_path, patch_launcher):
    files = {f"cm/app/f{i}.rb": "x = 1\n" for i in range(25)}
    ws = make_ws(tmp_path, files)
    sl = patch_launcher([("missing", "absent")] + [("ok", outcome(0))] * 20)
    res = validate_component(ws, {"id": "app", "tool": "chef"}, "cm/app", images=IMAGES)
    assert res.verdict == "pass"
    assert len([c for c in sl.calls if c["tool"] == "ruby"]) == 20


# ---------------------------------------------------------------------------
# puppet lane
# ---------------------------------------------------------------------------


def test_puppet_parser_validate_argv_and_pass(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/site/manifests/init.pp": "package { 'nginx': ensure => present }\n"})
    sl = patch_launcher([("ok", outcome(0))])
    res = validate_component(ws, {"id": "site", "tool": "puppet"}, "cm/site", images=IMAGES)
    assert res.verdict == "pass" and res.mode == "puppet-parser-validate"
    assert sl.calls[0]["argv"][:3] == ["puppet", "parser", "validate"]
    assert sl.calls[0]["argv"][3] == "{WS}/cm/site/manifests/init.pp"


def test_puppet_absent_skips(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/site/manifests/init.pp": "package { 'nginx': }\n"})
    patch_launcher([("missing", "runner image 'iacgenie-runner-cm-puppet:1.0.0' not found locally")])
    res = validate_component(ws, {"id": "site", "tool": "puppet"}, "cm/site", images=IMAGES)
    assert res.verdict == "skip"
    assert res.warning and "puppet unavailable" in res.warning


def test_puppet_missing_binary_in_image_skips(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/site/manifests/init.pp": "package { 'nginx': }\n"})
    patch_launcher([("ok", outcome(127, stderr="puppet: command not found"))])
    res = validate_component(ws, {"id": "site", "tool": "puppet"}, "cm/site", images=IMAGES)
    assert res.verdict == "skip"


def test_puppet_manifest_cap_twenty(tmp_path, patch_launcher):
    files = {f"cm/site/m{i}.pp": "# ok\n" for i in range(25)}
    ws = make_ws(tmp_path, files)
    sl = patch_launcher([("ok", outcome(0))])
    validate_component(ws, {"id": "site", "tool": "puppet"}, "cm/site", images=IMAGES)
    targets = [a for a in sl.calls[0]["argv"] if a.startswith("{WS}/")]
    assert len(targets) == 20


# ---------------------------------------------------------------------------
# cross-cutting behaviour
# ---------------------------------------------------------------------------


def test_missing_namespace_dir_skips_without_launching(tmp_path, patch_launcher):
    ws = tmp_path / "empty-ws"
    ws.mkdir()
    patch_launcher([])  # no launches allowed
    res = validate_component(ws, {"id": "ghost", "tool": "ansible"}, "cm/ghost",
                             images=IMAGES)
    assert res.verdict == "skip"
    assert "not present" in (res.warning or "")


def test_unsupported_tool_skips(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/x/f.txt": "x"})
    patch_launcher([])
    res = validate_component(ws, {"id": "x", "tool": "terraform"}, "cm/x", images=IMAGES)
    assert res.verdict == "skip"
    assert "unsupported" in (res.warning or "")


def test_timeout_env_override(monkeypatch, tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    sl = patch_launcher([("ok", outcome(0))])
    monkeypatch.setenv("CM_VALIDATE_TIMEOUT_ANSIBLE_S", "7.5")
    validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg", images=IMAGES)
    assert sl.calls[0]["timeout_s"] == 7.5


def test_allow_local_false_forwarded(tmp_path, patch_launcher):
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    sl = patch_launcher([("ok", outcome(0))])
    validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg",
                       images=IMAGES, allow_local=False)
    assert sl.allow_local is False


def test_validator_never_raises_on_internal_fault(tmp_path, monkeypatch):
    import services.gates.launcher as launcher_mod

    class ExplodingLauncher:
        def __init__(self, *a, **kw):
            raise RuntimeError("launcher init exploded")

    monkeypatch.setattr(launcher_mod, "ToolLauncher", ExplodingLauncher)
    ws = make_ws(tmp_path, {"cm/webcfg/site.yml": PLAYBOOK})
    res = validate_component(ws, {"id": "webcfg", "tool": "ansible"}, "cm/webcfg",
                             images=IMAGES)
    assert res.verdict == "error"
    assert "exploded" in (res.warning or "")


# ---------------------------------------------------------------------------
# path normalization (repair attribution contract)
# ---------------------------------------------------------------------------


def test_namespaced_rel_container_paths(tmp_path):
    ws = tmp_path / "ws"
    (ws / "cm/webcfg").mkdir(parents=True)
    (ws / "cm/webcfg/site.yml").write_text(PLAYBOOK)
    assert _namespaced_rel("/workspace/cm/webcfg/site.yml", ws, "cm/webcfg") == \
        "cm/webcfg/site.yml"


def test_namespaced_rel_host_absolute_paths(tmp_path):
    ws = tmp_path / "ws"
    (ws / "cm/webcfg").mkdir(parents=True)
    site = ws / "cm/webcfg/site.yml"
    site.write_text(PLAYBOOK)
    assert _namespaced_rel(str(site), ws, "cm/webcfg") == "cm/webcfg/site.yml"


def test_namespaced_rel_bare_relative_token(tmp_path):
    ws = tmp_path / "ws"
    (ws / "cm/webcfg").mkdir(parents=True)
    (ws / "cm/webcfg/site.yml").write_text(PLAYBOOK)
    assert _namespaced_rel("site.yml", ws, "cm/webcfg") == "cm/webcfg/site.yml"
    assert _namespaced_rel("elsewhere.yml", ws, "cm/webcfg") is None
