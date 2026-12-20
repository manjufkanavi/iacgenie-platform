# SPDX-License-Identifier: MPL-2.0
"""Card F4 (t_c0cca2d2): the chef honesty note on the config preview doc.

Chef HAS NO NATIVE NOOP (``cm_runner._LOOK_ARGV`` doctrine): the sandbox
verify re-runs the converge command inside a throwaway node container as an
idempotency proof, which must never be presented as a simulated apply. This
suite fences:

  * ``_success_note`` returns :data:`CHEF_PREVIEW_NOTE` for chef ONLY
    (case/space tolerant; ansible/puppet/empty/None stay note-free);
  * the note text carries the honesty phrases and NEVER the literal
    "dry-run";
  * the note is actually WIRED into the success-doc assembly BEFORE the
    sha256 line (source pin \u2014 the wiring cannot be silently dropped);
  * end-to-end: ``generate_preview`` with the sandbox chain stubbed carries
    ``note`` on a chef doc and omits the key on an ansible doc.

Pure python: no docker, no database, no network. Run with::

    cd platform/backend && env -u PYTHONPATH .venv/bin/python \
        -m pytest tests/unit/test_config_preview_note.py -q
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))


# ---------------------------------------------------------------------------
# 1. _success_note behaviour
# ---------------------------------------------------------------------------


def test_success_note_chef_returns_the_doctrine_note():
    from services.config_preview import CHEF_PREVIEW_NOTE, _success_note

    assert _success_note("chef") == CHEF_PREVIEW_NOTE


def test_success_note_case_and_space_tolerant():
    from services.config_preview import CHEF_PREVIEW_NOTE, _success_note

    assert _success_note(" Chef ") == CHEF_PREVIEW_NOTE
    assert _success_note("CHEF") == CHEF_PREVIEW_NOTE


@pytest.mark.parametrize("tool", ["ansible", "puppet", "", None, "opentofu"])
def test_success_note_other_tools_stay_silent(tool):
    from services.config_preview import _success_note

    assert _success_note(tool) is None


# ---------------------------------------------------------------------------
# 2. Note wording (honesty contract)
# ---------------------------------------------------------------------------


def test_chef_preview_note_wording_contract():
    from services.config_preview import CHEF_PREVIEW_NOTE

    assert "no native noop" in CHEF_PREVIEW_NOTE
    assert "not a simulated apply" in CHEF_PREVIEW_NOTE
    assert "dry-run" not in CHEF_PREVIEW_NOTE.lower()
    assert len(CHEF_PREVIEW_NOTE) <= 240


# ---------------------------------------------------------------------------
# 3. Source pin: the note is wired into the success-doc assembly
# ---------------------------------------------------------------------------


def test_success_note_wired_into_generate_preview_source():
    """Fence: dropping the note wiring must fail this test (test_p4 style)."""
    source = (BACKEND_ROOT / "services" / "config_preview.py").read_text(encoding="utf-8")
    assert "_success_note(" in source
    assert 'doc["note"] = note' in source
    # The digest must cover the note: note set BEFORE the sha256 line.
    note_pos = source.index('doc["note"] = note')
    tail = source[note_pos:]
    sha_pos = tail.index('doc["sha256"] = _doc_sha256(doc)')
    assert sha_pos > 0


# ---------------------------------------------------------------------------
# 4. End-to-end: generate_preview stamps the note (sandbox chain stubbed)
# ---------------------------------------------------------------------------


def _stub_chain(monkeypatch, tmp_path, tool: str) -> dict:
    """Stub every sandbox seam; return the spec + workspace dir for ``tool``."""
    from services import cm_runner, cm_sim_profiles
    from services import config_preview

    spec = {"components": [{"id": "webcfg", "tool": tool}]}
    ws = tmp_path / f"ws-{tool}"
    ns_dir = ws / "cm" / "webcfg"
    ns_dir.mkdir(parents=True)
    recipe = "recipe.rb" if tool == "chef" else ("site.yml" if tool == "ansible" else "site.pp")
    body = "- hosts: all\n" if tool == "ansible" else "# generated\n"
    (ns_dir / recipe).write_text(body, encoding="utf-8")

    policy = SimpleNamespace(
        enabled=True, project_id="p1", profile="sim-native", cm_tool="", image=""
    )

    async def fake_resolve_policy(project_id):
        return policy

    async def fake_apply_guard(session_id, pol, operation):
        return None

    async def fake_teardown(session_id):
        return None

    monkeypatch.setattr(cm_sim_profiles, "resolve_policy", fake_resolve_policy)
    monkeypatch.setattr(cm_sim_profiles, "apply_guard", fake_apply_guard)
    monkeypatch.setattr(cm_sim_profiles, "teardown_targets", fake_teardown)
    monkeypatch.setattr(cm_runner, "render_sandbox_workspace", lambda *a, **k: str(ws))
    monkeypatch.setattr(cm_runner, "spawn_node_containers", lambda *a, **k: ["cfg-1"])
    monkeypatch.setattr(
        cm_runner, "sandbox_exec", lambda *a, **k: {
            "exit_code": 0, "timed_out": False, "output_tail": "converged",
        }
    )
    monkeypatch.setattr(cm_runner, "resolve_sandbox_node_image", lambda t: f"img-{t}")
    # Persistence rides the metadata column; keep the unit test DB-free.
    async def fake_persist(session_id, doc):
        return None

    monkeypatch.setattr(config_preview, "_persist_stamp", fake_persist)
    return {"spec": spec, "ws_dir": str(ws)}


async def test_generate_preview_chef_doc_carries_note(monkeypatch, tmp_path):
    from services import config_preview

    config_preview.clear_preview_cache()
    ctx = _stub_chain(monkeypatch, tmp_path, "chef")
    doc = await config_preview.generate_preview("sid-chef", ctx["ws_dir"], ctx["spec"], "p1")
    assert doc.get("status") is None  # success doc, not an honest status
    assert doc["tool"] == "chef"
    assert doc.get("note") == config_preview.CHEF_PREVIEW_NOTE


async def test_generate_preview_ansible_doc_has_no_note(monkeypatch, tmp_path):
    from services import config_preview

    config_preview.clear_preview_cache()
    ctx = _stub_chain(monkeypatch, tmp_path, "ansible")
    doc = await config_preview.generate_preview("sid-ans", ctx["ws_dir"], ctx["spec"], "p1")
    assert doc.get("status") is None
    assert doc["tool"] == "ansible"
    assert "note" not in doc
