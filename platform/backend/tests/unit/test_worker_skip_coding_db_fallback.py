# SPDX-License-Identifier: MPL-2.0
"""Card 3 — worker skip_coding detection falls back to the DB (SC2/SD4).

The old inline block only consulted the PROCESS-LOCAL plan cache, which is
always empty in the celery worker \u2014 so a properly approved plan resume
re-coded and invalidated the approval forever. The extracted helper must:
  * cache MISS + DB approved-plan sha + gate OK + sandbox code \u21d2 True;
  * cache MISS + DB has NO plan sha \u21d2 False;
  * cache MISS + DB sha but gate NOT ok \u21d2 False;
  * keep the legacy cache-hit fast path.

Patch targets are the SOURCE modules (the helper imports function-locally):
services.plan_pipeline.* and human_loop.approval_service.ApprovalService.
"""

from unittest.mock import AsyncMock

import pytest

import celery_worker
from human_loop.approval_service import ApprovalService
import services.plan_pipeline as plan_pipeline_mod

JOB_ID = "job-skip-coding"


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    ws = tmp_path / JOB_ID
    ws.mkdir()
    (ws / "main.tf").write_text('resource "null_resource" "x" {}\n')
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    return str(ws)


class TestSkipCodingDbFallback:
    async def test_cache_miss_db_hit_approved_skips_coding(self, monkeypatch, sandbox):
        monkeypatch.setattr(plan_pipeline_mod, "get_cached_plan", lambda sid: None)

        async def _sha(sid):
            assert sid == JOB_ID
            return "abcdef123456"

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _sha)

        async def _gate(self, session_id, latest_plan_sha256):
            assert latest_plan_sha256 == "abcdef123456"
            return (True, "")

        monkeypatch.setattr(ApprovalService, "check_apply_gate", _gate)

        assert await celery_worker.detect_approved_plan_resume(JOB_ID) is True

    async def test_cache_miss_db_no_approval_does_not_skip(self, monkeypatch, sandbox):
        monkeypatch.setattr(plan_pipeline_mod, "get_cached_plan", lambda sid: None)

        async def _no_sha(sid):
            return None

        looked_up = []

        async def _sha(sid):
            looked_up.append(sid)
            return None

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _sha)

        async def _gate_never(self, session_id, latest_plan_sha256):  # pragma: no cover
            raise AssertionError("gate must not be consulted without a sha")

        monkeypatch.setattr(ApprovalService, "check_apply_gate", _gate_never)

        assert await celery_worker.detect_approved_plan_resume(JOB_ID) is False
        assert looked_up == [JOB_ID]  # DB fallback genuinely happened

    async def test_cache_miss_db_sha_but_gate_rejected(self, monkeypatch, sandbox):
        monkeypatch.setattr(plan_pipeline_mod, "get_cached_plan", lambda sid: None)

        async def _sha(sid):
            return "ffff00001111"

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _sha)

        async def _gate_denied(self, session_id, latest_plan_sha256):
            return (False, "Plan approval required before apply")

        monkeypatch.setattr(ApprovalService, "check_apply_gate", _gate_denied)

        assert await celery_worker.detect_approved_plan_resume(JOB_ID) is False

    async def test_cache_hit_fast_path_unchanged(self, monkeypatch, sandbox):
        monkeypatch.setattr(
            plan_pipeline_mod, "get_cached_plan", lambda sid: {"sha256": "cache99"}
        )

        async def _db_must_not_run(sid):  # pragma: no cover
            raise AssertionError("cache hit must not touch the DB")

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _db_must_not_run)

        seen = {}

        async def _gate(self, session_id, latest_plan_sha256):
            seen["sha"] = latest_plan_sha256
            return (True, "")

        monkeypatch.setattr(ApprovalService, "check_apply_gate", _gate)

        assert await celery_worker.detect_approved_plan_resume(JOB_ID) is True
        assert seen["sha"] == "cache99"

    async def test_approved_but_no_sandbox_code_does_not_skip(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))  # empty root
        monkeypatch.setattr(plan_pipeline_mod, "get_cached_plan", lambda sid: None)

        async def _sha(sid):
            return "abcd1234"

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _sha)

        async def _gate(self, session_id, latest_plan_sha256):
            return (True, "")

        monkeypatch.setattr(ApprovalService, "check_apply_gate", _gate)

        assert await celery_worker.detect_approved_plan_resume(JOB_ID) is False
