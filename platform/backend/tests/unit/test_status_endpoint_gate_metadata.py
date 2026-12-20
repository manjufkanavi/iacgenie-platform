# SPDX-License-Identifier: MPL-2.0
"""Card 2 — GET /api/generate/status/{job_id} surfaces the pending gate.

The frontend polls THIS endpoint (services/geminiService.pollGenerationStatus)
to learn WHICH review gate holds a HUMAN_REVIEW session, so the response must
carry pending_human_gate + escalation_reason from job metadata (and stay null
for older sessions that never stamped them).
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main as main_module

JOB_ID = "job-gate-status"


async def _call_status(job):
    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)
    with patch.object(main_module, "db_provider", provider):
        return await main_module.get_generation_status(JOB_ID, user={"uid": "u"})


class TestGenerationStatusGateFields:
    async def test_surfaces_gate_and_reason_from_metadata(self):
        job = {
            "id": JOB_ID,
            "status": "HUMAN_REVIEW",
            "logs": [],
            "code": [],
            "metadata": json.dumps(
                {
                    "pending_human_gate": "plan_approval",
                    "pending_plan_sha256": "abc123",
                    "escalation_reason": "apply blocked by plan gate: ...",
                }
            ),
        }
        resp = await _call_status(job)
        assert resp.pending_human_gate == "plan_approval"
        assert resp.escalation_reason.startswith("apply blocked by plan gate")
        # Legacy fields untouched.
        assert resp.job_id == JOB_ID
        assert resp.status == "HUMAN_REVIEW"

    async def test_legacy_job_without_gate_stamps_nulls(self):
        job = {"id": JOB_ID, "status": "running", "logs": [], "code": [], "metadata": None}
        resp = await _call_status(job)
        assert resp.pending_human_gate is None
        assert resp.escalation_reason is None

    async def test_dict_metadata_also_works(self):
        job = {
            "id": JOB_ID,
            "status": "HUMAN_REVIEW",
            "logs": [],
            "code": [],
            "metadata": {"pending_human_gate": "other", "escalation_reason": "sim guard failed"},
        }
        resp = await _call_status(job)
        assert resp.pending_human_gate == "other"
        assert resp.escalation_reason == "sim guard failed"
