# SPDX-License-Identifier: MPL-2.0
"""Regression pins for the generator E2E flow fixes (persist / sentinel / budget).

Offline discipline borrowed from tests/test_orchestrator_plan_gate.py: no Redis,
no MinIO, no Postgres. Every collaborator ``_finalize`` reaches for is swapped
into ``sys.modules`` so the assertions stay about the DB payload, not about
infrastructure.
"""

import json
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

from modules.workflow_engine.orchestrator import WorkflowOrchestrator  # noqa: E402
from modules.workflow_engine.state_machine import SessionState  # noqa: E402

FILES = [{"name": "main.tf", "content": 'resource "null_resource" "a" {}', "language": "hcl"}]


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeRecorder:
    """Records only the broadcasts ``_finalize`` emits."""

    def __init__(self):
        self.complete: List[tuple] = []
        self.review: List[tuple] = []
        self.failed: List[tuple] = []

    def broadcast_session_complete(self, session_id, status, files=None):
        self.complete.append((session_id, status, files))

    def broadcast_human_review(self, session_id, reason, **extra):
        self.review.append((session_id, reason, extra))

    def broadcast_session_failed(self, session_id, error):
        self.failed.append((session_id, error))

    def broadcast_phase_transition(self, session_id, frm, to):
        return 1


class FakeDb:
    def __init__(self):
        self.updates: List[tuple] = []
        self.merges: List[tuple] = []

    async def update_generation_job(self, job_id, payload):
        self.updates.append((job_id, payload))
        return True

    async def merge_generation_job_metadata(self, job_id, patch=None, pops=()):
        self.merges.append((job_id, patch, tuple(pops or ())))
        return True


class FakePersister:
    def __init__(self):
        self.uploads: List[Dict[str, Any]] = []

    async def upload_artifact(self, **kwargs):
        self.uploads.append(kwargs)


class FakeSessionManager:
    async def get_session(self, session_id):
        return None

    async def set_error(self, session_id, message):
        return None


class FakePersistenceAdapter:
    def __init__(self):
        self.calls: List[Dict[str, Any]] = []

    def update_session_status(self, **kwargs):
        self.calls.append(kwargs)


def _fake_module(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


@pytest.fixture
def finalize_env(monkeypatch):
    """Swap the four collaborators ``_finalize`` imports for inert doubles."""
    db = FakeDb()
    persister = FakePersister()
    adapter = FakePersistenceAdapter()

    monkeypatch.setitem(
        sys.modules, "db.db_provider", _fake_module("db.db_provider", db_provider=db)
    )
    monkeypatch.setitem(
        sys.modules,
        "modules.workflow_engine.session_manager",
        _fake_module(
            "modules.workflow_engine.session_manager", session_manager=FakeSessionManager()
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "modules.artifact_store.artifact_persister",
        _fake_module(
            "modules.artifact_store.artifact_persister", artifact_persister=persister
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "db.adapters.persistence_adapter",
        _fake_module(
            "db.adapters.persistence_adapter", persistence_adapter=adapter
        ),
    )

    recorder = FakeRecorder()
    orch = WorkflowOrchestrator(
        postgres_url=None,
        event_broadcast=recorder,
        agent_executor=None,
        tofu_runner=None,
    )
    return {"db": db, "persister": persister, "adapter": adapter, "recorder": recorder, "orch": orch}


# ---------------------------------------------------------------------------
# B1 — code must survive a HUMAN_REVIEW pause
# ---------------------------------------------------------------------------


async def test_finalize_persists_code_when_paused_at_human_review(finalize_env):
    """GET /api/workflow/<sid>/code must not come back empty on a review pause."""
    state = {
        "status": SessionState.HUMAN_REVIEW.value,
        "generated_code": json.dumps(FILES),
        "metadata": {"refined_spec": "EKS + DynamoDB"},
    }

    await finalize_env["orch"]._finalize("sess-review-1", state)

    payloads = [payload for _, payload in finalize_env["db"].updates]
    assert payloads, "finalize must write the generation job row"
    payload = payloads[-1]
    assert payload["status"] == SessionState.HUMAN_REVIEW.value
    assert payload.get("code"), "generated code must persist even while paused"
    assert [f["name"] for f in payload["code"]] == ["main.tf"]
    # Handoff to the Celery broadcast is unchanged.
    assert [f["name"] for f in state["generated_files"]] == ["main.tf"]


async def test_finalize_omits_code_key_when_nothing_was_generated(finalize_env):
    """Empty generations must not stamp an empty list over an existing payload."""
    state = {"status": SessionState.COMPLETED.value, "generated_code": "", "metadata": {}}

    await finalize_env["orch"]._finalize("sess-empty-1", state)

    payload = finalize_env["db"].updates[-1][1]
    assert "code" not in payload


# ---------------------------------------------------------------------------
# B2 — transport sentinels must never reach a written .tf
# ---------------------------------------------------------------------------


def test_parse_generated_code_strips_begin_end_file_sentinels_and_fences():
    from modules.agent_executor.process_pool import _parse_generated_code

    raw = (
        "BEGIN_FILE\n"
        "FILE: dynamodb.tf\n"
        "```hcl\n"
        'resource "aws_dynamodb_table" "locks" {\n'
        '  name = "locks"\n'
        "}\n"
        "```\n"
        "END_FILE\n"
        "BEGIN_FILE\n"
        "FILE: locals.tf\n"
        "```\n"
        'locals {\n  env = "prod"\n}\n'
        "```\n"
        "END_FILE\n"
    )

    files = _parse_generated_code(raw)

    assert [f["name"] for f in files] == ["dynamodb.tf", "locals.tf"]
    for info in files:
        assert "BEGIN_FILE" not in info["content"]
        assert "END_FILE" not in info["content"]
        assert "```" not in info["content"]
    assert files[0]["content"].rstrip().endswith("}")


def test_strip_transport_sentinels_leaves_real_hcl_untouched():
    from modules.agent_executor.process_pool import _strip_transport_sentinels

    body = ['variable "region" {', '  type = string', "}"]
    assert _strip_transport_sentinels(["BEGIN_FILE", *body, "END_FILE"]) == body


# ---------------------------------------------------------------------------
# B3 — coder output budget floor + truncation visibility
# ---------------------------------------------------------------------------


def test_coder_max_tokens_has_a_32768_effective_floor():
    from celery_worker import CODER_MAX_TOKENS_FLOOR, _coder_max_tokens

    assert CODER_MAX_TOKENS_FLOOR == 32768
    assert _coder_max_tokens(None) == 32768
    assert _coder_max_tokens({}) == 32768
    # The legacy 4k default (and anything smaller) is RAISED, never honoured.
    assert _coder_max_tokens({"max_tokens": 4000}) == 32768
    assert _coder_max_tokens({"max_tokens": 512}) == 32768
    # A deliberately large configured budget still wins.
    assert _coder_max_tokens({"max_tokens": 40000}) == 40000


def test_coder_finish_reason_detects_length_cap():
    from celery_worker import _coder_finish_reason

    assert _coder_finish_reason({"choices": [{"finish_reason": "length"}]}) == "length"
    assert _coder_finish_reason({"choices": [{"finish_reason": "stop"}]}) == "stop"
    assert _coder_finish_reason({"choices": []}) == ""
    assert _coder_finish_reason({"text": "legacy"}) == ""
