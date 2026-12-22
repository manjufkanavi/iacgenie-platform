# SPDX-License-Identifier: MPL-2.0
"""One-click composite approval card: honest-doc persistence + shared predicate.

Fences the fix for the ``cm_sim_enabled=false`` dead end:

  * EVERY terminal doc from ``generate_preview`` (success OR honest status) is
    cached in-process AND persisted via ``merge_generation_job_metadata`` —
    honest ``sim_disabled`` docs included (they ARE the review content);
  * determinism fence: two honest regenerations yield the SAME sha256, so
    re-stamps are idempotent;
  * ``composite_stamp_validity`` truth table (check order + reason codes).

Real ``generate_preview`` with the sandbox chain stubbed (pattern copied from
``tests/unit/test_config_preview_note.py``). NO docker, no database. Run with::

    cd platform/backend && env -u PYTHONPATH .venv/bin/python \\
        -m pytest tests/unit/test_config_preview_honest_persistence.py -q
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))


class RecordingProvider:
    """db_provider double that records metadata merges."""

    def __init__(self):
        self.merges = []

    async def merge_generation_job_metadata(self, session_id, patch=None, pops=()):
        self.merges.append((session_id, dict(patch or {})))
        return True


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    from services import config_preview

    config_preview.clear_preview_cache()
    provider = RecordingProvider()
    monkeypatch.setattr("db.db_provider.db_provider", provider)
    yield provider
    config_preview.clear_preview_cache()


def _stub_chain(monkeypatch, tmp_path, *, enabled: bool) -> dict:
    """Stub every sandbox seam; policy.enabled toggles success vs sim_disabled."""
    from services import cm_runner, cm_sim_profiles

    spec = {"components": [{"id": "webcfg", "tool": "ansible"}]}
    ws = tmp_path / "ws"
    ns_dir = ws / "cm" / "webcfg"
    ns_dir.mkdir(parents=True)
    (ns_dir / "site.yml").write_text("- hosts: all\n", encoding="utf-8")

    policy = SimpleNamespace(
        enabled=enabled, project_id="p1", profile="sim-native", cm_tool="", image=""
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
    return {"spec": spec, "ws_dir": str(ws)}


# ---------------------------------------------------------------------------
# Honest docs are cached AND persisted (the dead-end fix)
# ---------------------------------------------------------------------------


async def test_honest_sim_disabled_doc_is_cached_and_persisted(
    monkeypatch, tmp_path, _isolated
):
    from services import config_preview

    ctx = _stub_chain(monkeypatch, tmp_path, enabled=False)
    doc = await config_preview.generate_preview("sid-honest", ctx["ws_dir"], ctx["spec"], "p1")
    assert doc.get("status") == "sim_disabled"
    # In-process mirror populated...
    cached = config_preview._preview_cache.get("sid-honest")
    assert cached is not None and cached["sha256"] == doc["sha256"]
    # ...AND persisted through the metadata merge.
    assert len(_isolated.merges) >= 1
    sid, patch = _isolated.merges[-1]
    assert sid == "sid-honest"
    assert patch["config_preview"]["status"] == "sim_disabled"
    assert patch["config_preview"]["sha256"] == doc["sha256"]


async def test_honest_doc_regeneration_is_deterministic(monkeypatch, tmp_path):
    from services import config_preview

    ctx = _stub_chain(monkeypatch, tmp_path, enabled=False)
    first = await config_preview.generate_preview("sid-det", ctx["ws_dir"], ctx["spec"], "p1")
    second = await config_preview.generate_preview("sid-det", ctx["ws_dir"], ctx["spec"], "p1")
    # Determinism fence: identical sha256 -> idempotent re-stamps.
    assert first["sha256"] == second["sha256"]
    assert first == second


async def test_success_doc_persistence_unchanged(monkeypatch, tmp_path, _isolated):
    from services import config_preview

    ctx = _stub_chain(monkeypatch, tmp_path, enabled=True)
    doc = await config_preview.generate_preview("sid-ok", ctx["ws_dir"], ctx["spec"], "p1")
    assert not doc.get("status")  # success doc
    assert _isolated.merges
    sid, patch = _isolated.merges[-1]
    assert sid == "sid-ok"
    assert patch["config_preview"]["sha256"] == doc["sha256"]
    assert "status" not in patch["config_preview"]


# ---------------------------------------------------------------------------
# composite_stamp_validity truth table
# ---------------------------------------------------------------------------

PLAN_SHA = "a" * 64
CUR_DIGEST = "d" * 64


def _success_preview():
    return {"sha256": "p" * 64, "inputs_digest": CUR_DIGEST}


def _honest_preview():
    return {"status": "sim_disabled", "detail": "disabled", "sha256": "q" * 64}


def _stamp(preview, digest=CUR_DIGEST):
    return {
        "plan_sha256": PLAN_SHA,
        "config_preview_sha256": preview["sha256"],
        "config_preview_inputs_digest": digest,
    }


def test_predicate_valid_success_stamp():
    from services.config_preview import composite_stamp_validity

    preview = _success_preview()
    assert composite_stamp_validity(_stamp(preview), preview, PLAN_SHA, CUR_DIGEST) == (True, "")


def test_predicate_valid_honest_stamp():
    from services.config_preview import composite_stamp_validity

    preview = _honest_preview()
    # Honest docs carry no inputs_digest but bind sha + workspace digest.
    assert composite_stamp_validity(_stamp(preview), preview, PLAN_SHA, CUR_DIGEST) == (True, "")


@pytest.mark.parametrize("stamp", [None, {}, [], "nope", 42])
def test_predicate_no_stamp(stamp):
    from services.config_preview import composite_stamp_validity

    ok, code = composite_stamp_validity(stamp, _success_preview(), PLAN_SHA, CUR_DIGEST)
    assert (ok, code) == (False, "no_stamp")


def test_predicate_plan_sha_mismatch():
    from services.config_preview import composite_stamp_validity

    preview = _success_preview()
    stamp = _stamp(preview)
    other = dict(stamp, plan_sha256="b" * 64)
    assert composite_stamp_validity(other, preview, PLAN_SHA, CUR_DIGEST)[1] == "plan_sha_mismatch"
    assert composite_stamp_validity(stamp, preview, "", CUR_DIGEST)[1] == "plan_sha_mismatch"
    assert composite_stamp_validity(stamp, preview, None, CUR_DIGEST)[1] == "plan_sha_mismatch"


def test_predicate_preview_missing():
    from services.config_preview import composite_stamp_validity

    preview = _success_preview()
    for bad in (None, {}, []):
        assert composite_stamp_validity(_stamp(preview), bad, PLAN_SHA, CUR_DIGEST)[1] == "preview_missing"


def test_predicate_preview_sha_mismatch():
    from services.config_preview import composite_stamp_validity

    preview = _success_preview()
    changed = dict(preview, sha256="n" * 64)
    ok, code = composite_stamp_validity(_stamp(preview), changed, PLAN_SHA, CUR_DIGEST)
    assert (ok, code) == (False, "preview_sha_mismatch")


def test_predicate_inputs_changed_fail_closed_on_empty_digest():
    from services.config_preview import composite_stamp_validity

    preview = _success_preview()
    stamp = _stamp(preview)
    # Empty current digest fails closed...
    assert composite_stamp_validity(stamp, preview, PLAN_SHA, "")[1] == "inputs_changed"
    assert composite_stamp_validity(stamp, preview, PLAN_SHA, None)[1] == "inputs_changed"
    # ...and a drifted stamp digest is refused too.
    assert composite_stamp_validity(
        _stamp(preview, digest="x" * 64), preview, PLAN_SHA, CUR_DIGEST
    )[1] == "inputs_changed"


def test_predicate_preview_stale_for_success_docs_only():
    from services.config_preview import composite_stamp_validity

    # Success doc whose own inputs_digest lags the workspace -> stale.
    stale = {"sha256": "p" * 64, "inputs_digest": "s" * 64}
    ok, code = composite_stamp_validity(_stamp(stale), stale, PLAN_SHA, CUR_DIGEST)
    assert (ok, code) == (False, "preview_stale")
    # Honest docs are NOT flagged stale by the inputs clause (no inputs_digest key).
    honest = _honest_preview()
    assert composite_stamp_validity(_stamp(honest), honest, PLAN_SHA, CUR_DIGEST) == (True, "")
