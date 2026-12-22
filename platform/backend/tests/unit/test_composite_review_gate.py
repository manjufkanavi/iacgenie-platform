# SPDX-License-Identifier: MPL-2.0
"""Card P2.1 items 3-4: the combined review envelope + apply-gate atomicity.

Router-level TestClient over ``routers/tofu.py`` following
``tests/test_plan_gate.py::make_client`` doubles, plus direct
``ApprovalService.check_apply_gate`` assertions. NO docker anywhere:
``config_preview.generate_preview`` / ``cached_preview`` / ``inputs_digest``
are monkeypatched (the real ones shell out to the sandbox chain).

Covered:
  * legacy characterization: flat-spec GET /plan key-set == today's shape;
    approve -> single stamp; gate unchanged.
  * composite envelope: review_mode, infra_plan mirrors legacy keys,
    config_preview carries tool/mode/fidelity/exit_code; preview generated
    once and served from cache on the second GET.
  * atomicity/rejection: approve without preview -> 409; stale digest -> 409;
    honest sim_disabled -> 409; success -> BOTH stamps present (metadata FIRST,
    then plan row); HALF-stamped state -> gate refuses; both stamped -> apply
    proceeds; revoke -> gate blocks again.
  * gate fail-closed on repository outage.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))

import db.db_provider as db_provider_mod  # noqa: E402
import routers.tofu as tofu_mod  # noqa: E402
import utils.workspace_security as ws_mod  # noqa: E402
from human_loop.approval_service import ApprovalService  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import config_preview as cp_mod  # noqa: E402
from services import plan_pipeline as pp  # noqa: E402
from tests.test_plan_gate import (  # noqa: E402
    TFPLAN_BYTES,
    FakeApprovalRepo,
    FakePersister,
    FakeRunner,
    FakeTofuRepo,
    RecordingBroadcaster,
)
from tests.test_tofu_router import (  # noqa: E402
    DEFAULT_USER,
    OWNER_UID,
    FakeAdapter,
    StubLimiter,
    _write_meta,
)

_PRISTINE_GET_RUNNER = tofu_mod.get_runner

COMPOSITE_SPEC = {
    "resources": [{"type": "aws_s3_bucket", "name": "b"}],
    "components": [
        {"id": "infra", "tool": "opentofu", "resources": ["b"]},
        {"id": "webcfg", "tool": "ansible"},
    ],
}
FLAT_SPEC = {"resources": [{"type": "aws_s3_bucket", "name": "b"}]}

DIGEST = "d" * 64

LEGACY_KEYS = {
    "session_id",
    "plan",
    "resource_summary",
    "plan_sha256",
    "approved",
    "approval",
    "artifacts",
}


def make_preview_doc(**overrides):
    doc = {
        "session_id": "sess1",
        "tool": "ansible",
        "mode": "verify",
        "argv": ["ansible-playbook", "--check"],
        "exit_code": 0,
        "ok": True,
        "output_tail": "",
        "targets": ["iacgenie-sandbox-sess1-0"],
        "profile": "container-native",
        "node_topology": "container-native",
        "fidelity": "SIMULATED",
        "inputs_digest": DIGEST,
        "generated_at": "2026-12-17T00:00:00+00:00",
        "sha256": "p" * 64,
    }
    doc.update(overrides)
    return doc


class PreviewStore:
    """In-memory stand-in for the config_preview public surface (no docker)."""

    def __init__(self):
        self.docs = {}
        self.generate_calls = 0
        #: When set, generate_preview returns THIS doc instead of a fresh
        #: success doc (models "regeneration still mismatches" / honest docs).
        self.regen_doc = None

    async def cached_preview(self, session_id, job=None):
        return self.docs.get(session_id)

    async def generate_preview(self, session_id, ws_dir, spec, project_id):
        self.generate_calls += 1
        doc = dict(self.regen_doc) if self.regen_doc is not None else make_preview_doc()
        self.docs[session_id] = doc
        return dict(doc)


class ExplodingRepo:
    """Repository outage double: every read raises."""

    def upsert_approval(self, *args, **kwargs):
        raise RuntimeError("repo down")

    def get_approval(self, session_id):
        raise RuntimeError("repo down")

    def revoke(self, session_id):
        raise RuntimeError("repo down")


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    def _make(spec=None):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        cache_clear = getattr(_PRISTINE_GET_RUNNER, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()
        sess = _write_meta(tmp_path, "sess1", {"user_id": OWNER_UID, "project_id": "proj-1"})
        (sess / "tfplan").write_bytes(TFPLAN_BYTES)
        pp.clear_plan_cache()
        cp_mod.clear_preview_cache()

        runner = FakeRunner(tmp_path)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)
        monkeypatch.setattr(tofu_mod, "stage_limiter", StubLimiter(allowed=True))
        monkeypatch.setattr(tofu_mod, "status_limiter", StubLimiter(allowed=True))

        # Generation-job double: optional spec + recording metadata merge.
        events = []
        job = {
            "id": "sess1",
            "project_id": "proj-1",
            "refined_spec": json.dumps(spec) if spec is not None else None,
            "metadata": {},
        }

        async def get_generation_job(session_id):
            return dict(job)

        async def merge_generation_job_metadata(session_id, patch=None, pops=()):
            events.append(("merge", dict(patch or {})))
            job["metadata"].update(dict(patch or {}))
            return True

        provider_double = SimpleNamespace(
            adapter=FakeAdapter(),
            get_generation_job=get_generation_job,
            merge_generation_job_metadata=merge_generation_job_metadata,
        )
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        # The gate's lazy import source (human_loop.approval_service).
        monkeypatch.setattr(db_provider_mod, "db_provider", provider_double)
        tofu_mod._last_results.clear()

        import modules.artifact_store.artifact_persister as ap_mod
        import repositories.tofu_repository as tr_mod

        persister = FakePersister()
        repo = FakeTofuRepo()
        monkeypatch.setattr(ap_mod, "artifact_persister", persister)
        monkeypatch.setattr(tr_mod, "get_tofu_repository", lambda: repo)

        broadcaster = RecordingBroadcaster()
        approvals = FakeApprovalRepo()
        real_upsert = approvals.upsert_approval

        def upsert_recording(*args, **kwargs):
            events.append(("upsert", args[1]))
            return real_upsert(*args, **kwargs)

        monkeypatch.setattr(approvals, "upsert_approval", upsert_recording)
        monkeypatch.setattr(tofu_mod, "_get_broadcaster", lambda: broadcaster)
        service = ApprovalService(repository=approvals)
        monkeypatch.setattr(tofu_mod, "plan_approval_service", service)

        # NO docker: the whole preview surface is doubled.
        store = PreviewStore()
        monkeypatch.setattr(cp_mod, "cached_preview", store.cached_preview)
        monkeypatch.setattr(cp_mod, "generate_preview", store.generate_preview)
        monkeypatch.setattr(cp_mod, "inputs_digest", lambda ws_dir, spec: DIGEST)

        from services import sim_profiles

        async def _sim_floci_native(session_id):
            return sim_profiles.SimPolicy(
                sim_target="floci", sim_profile_id="floci-native", sim_enabled=True
            )

        monkeypatch.setattr(sim_profiles, "resolve_policy", _sim_floci_native)

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(DEFAULT_USER)
        client = TestClient(app)
        return SimpleNamespace(
            client=client,
            tmp_path=tmp_path,
            runner=runner,
            approvals=approvals,
            service=service,
            job=job,
            store=store,
            events=events,
        )

    yield _make
    pp.clear_plan_cache()
    cp_mod.clear_preview_cache()


def _plan(env):
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results["sess1:validate"] = {"ok": True}
    assert env.client.post("/api/tofu/sess1/plan", json={"attempt": 1}).status_code == 200


def _latest_sha():
    return pp.get_cached_plan("sess1")["sha256"]


# ---------------------------------------------------------------------------
# Legacy characterization (byte-identical shape)
# ---------------------------------------------------------------------------


def test_legacy_flat_get_plan_keyset_is_today_shape(make_client):
    env = make_client(spec=FLAT_SPEC)
    _plan(env)

    payload = env.client.get("/api/tofu/sess1/plan").json()
    assert set(payload.keys()) == LEGACY_KEYS
    assert "review_mode" not in payload
    assert env.store.generate_calls == 0

    approved = env.client.post("/api/tofu/sess1/plan/approve", json={})
    assert approved.status_code == 200
    assert set(approved.json().keys()) == {
        "session_id",
        "approved",
        "plan_sha256",
        "approval",
    }
    # Single stamp only: no metadata write, no composite response keys.
    assert env.job["metadata"] == {}
    assert [kind for kind, _ in env.events] == ["upsert"]


def test_legacy_missing_spec_degrades_to_legacy_shape(make_client):
    env = make_client(spec=None)  # unreadable/absent spec -> non-composite
    _plan(env)
    payload = env.client.get("/api/tofu/sess1/plan").json()
    assert set(payload.keys()) == LEGACY_KEYS


async def test_legacy_flat_gate_unchanged(make_client):
    env = make_client(spec=FLAT_SPEC)
    _plan(env)
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert (ok, reason) == (False, reason)  # no approval yet
    assert "Plan approval required" in reason
    env.client.post("/api/tofu/sess1/plan/approve", json={})
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert (ok, reason) == (True, "")


# ---------------------------------------------------------------------------
# Composite envelope
# ---------------------------------------------------------------------------


def test_composite_envelope_and_lazy_preview_cache(make_client):
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)

    payload = env.client.get("/api/tofu/sess1/plan").json()
    assert payload["review_mode"] == "composite"
    assert payload["session_id"] == "sess1"
    assert set(payload["infra_plan"].keys()) == LEGACY_KEYS - {"session_id"}
    assert payload["infra_plan"]["approved"] is False
    assert set(payload["artifacts"].keys()) == {"plan_minio_key", "tfplan_minio_key"}
    preview = payload["config_preview"]
    assert preview["tool"] == "ansible"
    assert preview["mode"] == "verify"
    assert preview["fidelity"] == "SIMULATED"
    assert preview["exit_code"] == 0
    assert payload["approved"] is False
    assert env.store.generate_calls == 1

    # Second GET serves the cached preview: no regeneration.
    again = env.client.get("/api/tofu/sess1/plan").json()
    assert again["config_preview"]["sha256"] == preview["sha256"]
    assert env.store.generate_calls == 1


# ---------------------------------------------------------------------------
# Atomicity / rejection at approve time
# ---------------------------------------------------------------------------


def test_approve_lazily_generates_and_stamps_both_halves(make_client):
    """GET-parity lazy generation at approve time: ONE click stamps BOTH halves."""
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    # No cached preview at all -> approve regenerates ONCE and stamps.

    resp = env.client.post("/api/tofu/sess1/plan/approve", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["approved"] is True
    assert body["composite"] is True
    assert body["config_preview_sha256"] == ("p" * 64)
    assert env.store.generate_calls == 1
    assert [kind for kind, _ in env.events] == ["merge", "upsert"]
    stamp = env.job["metadata"]["composite_approval"]
    assert stamp["plan_sha256"] == body["plan_sha256"]
    assert stamp["config_preview_sha256"] == ("p" * 64)
    assert stamp["config_preview_inputs_digest"] == DIGEST
    assert "config_preview_status" not in stamp
    assert env.approvals.rows["sess1"]["plan_sha256"] == body["plan_sha256"]
    # Follow-up GET reports BOTH halves approved.
    payload = env.client.get("/api/tofu/sess1/plan").json()
    assert payload["approved"] is True


def test_approve_with_stale_digest_is_409(make_client):
    """Regeneration still mismatching the workspace digest -> honest 409."""
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    stale = make_preview_doc(inputs_digest="s" * 64, sha256="z" * 64)
    env.store.docs["sess1"] = dict(stale)
    env.store.regen_doc = dict(stale)  # parity regeneration WAS attempted...

    resp = env.client.post("/api/tofu/sess1/plan/approve", json={})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["error_code"] == "CONFIG_PREVIEW_REQUIRED"
    assert detail["reason"].startswith("stale")
    # ...but the freshly regenerated doc still mismatches -> NO partial approval.
    assert env.store.generate_calls == 1
    assert env.approvals.rows == {}
    assert env.job["metadata"] == {}


def test_approve_with_honest_sim_disabled_stamps_composite_approval(make_client):
    """The honest doc IS the review content: approving signs it (audit key set)."""
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    honest = {
        "status": "sim_disabled",
        "detail": "cm sandbox disabled",
        "sha256": "q" * 64,
    }
    env.store.docs["sess1"] = dict(honest)
    env.store.regen_doc = dict(honest)

    resp = env.client.post("/api/tofu/sess1/plan/approve", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["approved"] is True
    assert body["composite"] is True
    assert body["config_preview_sha256"] == ("q" * 64)
    assert [kind for kind, _ in env.events] == ["merge", "upsert"]
    stamp = env.job["metadata"]["composite_approval"]
    assert stamp["config_preview_status"] == "sim_disabled"
    assert stamp["config_preview_sha256"] == ("q" * 64)
    assert env.approvals.rows["sess1"]["plan_sha256"] == body["plan_sha256"]
    payload = env.client.get("/api/tofu/sess1/plan").json()
    assert payload["approved"] is True


def test_approve_upgrades_honest_cache_to_success(make_client):
    """Honest doc cached but regeneration now succeeds -> success stamp, no audit key."""
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    env.store.docs["sess1"] = {
        "status": "sim_disabled",
        "detail": "cm sandbox disabled",
        "sha256": "q" * 64,
    }
    # Default regen returns the fresh SUCCESS doc.

    resp = env.client.post("/api/tofu/sess1/plan/approve", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["config_preview_sha256"] == ("p" * 64)
    assert env.store.generate_calls == 1
    stamp = env.job["metadata"]["composite_approval"]
    assert "config_preview_status" not in stamp
    assert stamp["config_preview_sha256"] == ("p" * 64)


def test_approve_success_writes_both_stamps_metadata_first(make_client):
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    doc = make_preview_doc()
    env.store.docs["sess1"] = doc

    resp = env.client.post("/api/tofu/sess1/plan/approve", json={"comment": "ship"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["approved"] is True
    assert body["composite"] is True
    assert body["config_preview_sha256"] == doc["sha256"]
    # Fresh cached success doc -> NO regeneration needed at approve time.
    assert env.store.generate_calls == 0

    # Dual stamp present: metadata FIRST, then the plan row.
    assert [kind for kind, _ in env.events] == ["merge", "upsert"]
    stamp = env.job["metadata"]["composite_approval"]
    assert stamp["plan_sha256"] == body["plan_sha256"]
    assert stamp["config_preview_sha256"] == doc["sha256"]
    assert stamp["config_preview_inputs_digest"] == DIGEST
    assert env.approvals.rows["sess1"]["plan_sha256"] == body["plan_sha256"]

    # The review endpoint now reports BOTH halves approved.
    payload = env.client.get("/api/tofu/sess1/plan").json()
    assert payload["approved"] is True


# ---------------------------------------------------------------------------
# check_apply_gate: gate-level atomicity + fail-closed
# ---------------------------------------------------------------------------


async def test_gate_refuses_half_stamped_state_plan_row_only(make_client):
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    doc = make_preview_doc()
    env.store.docs["sess1"] = doc
    # Full composite approval succeeds...
    assert env.client.post("/api/tofu/sess1/plan/approve", json={}).status_code == 200
    # ...but SIMULATE the partial write: drop the metadata half.
    env.job["metadata"].pop("composite_approval")
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert ok is False
    assert "Composite review required" in reason


async def test_gate_refuses_half_stamped_state_metadata_only(make_client):
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    doc = make_preview_doc()
    env.store.docs["sess1"] = doc
    assert env.client.post("/api/tofu/sess1/plan/approve", json={}).status_code == 200
    # SIMULATE the other partial write: the plan row is gone but the stamp lingers.
    env.approvals.rows.pop("sess1")
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert ok is False
    assert "Plan approval required" in reason


async def test_gate_passes_when_both_stamps_match(make_client):
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    doc = make_preview_doc()
    env.store.docs["sess1"] = doc
    assert env.client.post("/api/tofu/sess1/plan/approve", json={}).status_code == 200
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert (ok, reason) == (True, "")


async def test_gate_passes_when_honest_doc_stamped(make_client):
    """End-to-end: honest sim_disabled stamped via approve -> gate accepts it."""
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    honest = {
        "status": "sim_disabled",
        "detail": "cm sandbox disabled",
        "sha256": "q" * 64,
    }
    env.store.docs["sess1"] = dict(honest)
    env.store.regen_doc = dict(honest)
    assert env.client.post("/api/tofu/sess1/plan/approve", json={}).status_code == 200
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert (ok, reason) == (True, "")


async def test_gate_blocks_again_after_revoke(make_client):
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    doc = make_preview_doc()
    env.store.docs["sess1"] = doc
    env.client.post("/api/tofu/sess1/plan/approve", json={})
    revoked = env.client.post("/api/tofu/sess1/plan/revoke")
    assert revoked.status_code == 200
    # The lingering composite stamp is inert without the plan row.
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert ok is False
    assert "Plan approval required" in reason


async def test_gate_rejects_changed_preview_or_inputs(make_client):
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    doc = make_preview_doc()
    env.store.docs["sess1"] = doc
    env.client.post("/api/tofu/sess1/plan/approve", json={})

    # Preview document itself changed (different sha) -> refuse.
    env.store.docs["sess1"] = make_preview_doc(sha256="n" * 64)
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert ok is False
    assert "Config preview changed" in reason

    # Generated inputs changed under the same doc sha -> refuse.
    env.store.docs["sess1"] = doc
    env.job["metadata"]["composite_approval"]["config_preview_inputs_digest"] = "x" * 64
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert ok is False
    assert "configuration inputs changed" in reason


async def test_gate_fail_closed_on_repository_outage(make_client):
    env = make_client(spec=FLAT_SPEC)
    _plan(env)
    outage = ApprovalService(repository=ExplodingRepo())
    ok, reason = await outage.check_apply_gate("sess1", _latest_sha())
    assert ok is False
    assert "check failed" in reason


async def test_gate_degrades_to_legacy_when_job_unreadable(make_client, monkeypatch):
    env = make_client(spec=COMPOSITE_SPEC)
    _plan(env)
    doc = make_preview_doc()
    env.store.docs["sess1"] = doc
    env.client.post("/api/tofu/sess1/plan/approve", json={})

    async def _broken(session_id):
        raise RuntimeError("db blip")

    failing = SimpleNamespace(
        adapter=FakeAdapter(),
        get_generation_job=_broken,
        merge_generation_job_metadata=None,
    )
    monkeypatch.setattr(db_provider_mod, "db_provider", failing)
    # P0.1 precedent: unreadable job -> treated as NON-composite (loud log),
    # the plan-row digest check still applies.
    ok, reason = await env.service.check_apply_gate("sess1", _latest_sha())
    assert (ok, reason) == (True, "")
