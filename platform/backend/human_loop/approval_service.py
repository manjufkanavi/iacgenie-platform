# SPDX-License-Identifier: MPL-2.0
"""ApprovalService — stub approvals plus the VFY-2.2 plan gate.

The historical stub methods (:meth:`ApprovalService.request_approval` and
:meth:`ApprovalService.submit_approval`) are relied upon by ``routers/pipeline.py`` and
are intentionally left untouched. The plan-gate methods added below talk to
``repositories.plan_approval_repository`` (schema: migration 012) and are the single
predicate behind "no approved plan, no apply".
"""
import asyncio
import logging
import uuid
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class ApprovalService:
    """Stub approval service — returns success with no-op behavior."""

    def __init__(self, repository: Optional[Any] = None) -> None:
        #: Injected repository (tests); ``None`` resolves the module singleton lazily.
        self._repository = repository

    def _repo(self) -> Any:
        """Lazy repository resolution (keeps this module import-light)."""
        if self._repository is not None:
            return self._repository
        from repositories.plan_approval_repository import get_plan_approval_repository

        return get_plan_approval_repository()

    async def request_approval(self, session_id: str, approval_type: str, context: Optional[dict] = None):
        logger.info(f"[HUMAN LOOP] Approval requested for session {session_id}, type={approval_type}")
        token = str(uuid.uuid4())
        return {
            "success": True,
            "approval_token": token,
        }

    async def submit_approval(self, approval_token: str, approved: bool, comments: Optional[str] = None):
        logger.info(f"[HUMAN LOOP] Approval submitted: token={approval_token}, approved={approved}")
        return {
            "success": True,
            "approved": approved,
        }

    # ------------------------------------------------------------------
    # VFY-2.2 plan approval gate
    # ------------------------------------------------------------------

    async def record_plan_approval(
        self,
        session_id: str,
        plan_sha256: str,
        approved_by: Optional[str] = None,
        comment: Optional[str] = None,
        plan_run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Bind ``session_id`` to ``plan_sha256`` (upsert) and return the stored row."""
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string")
        if not isinstance(plan_sha256, str) or not plan_sha256.strip():
            raise ValueError("plan_sha256 must be a non-empty string")
        return await asyncio.to_thread(
            self._repo().upsert_approval,
            session_id,
            plan_sha256,
            approved_by,
            comment,
            plan_run_id,
        )

    async def get_plan_approval(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Return the recorded approval for a session, or ``None``."""
        return await asyncio.to_thread(self._repo().get_approval, session_id)

    async def revoke_plan_approval(self, session_id: str) -> bool:
        """Withdraw the approval for a session; ``True`` when a row existed."""
        return await asyncio.to_thread(self._repo().revoke, session_id)

    async def check_apply_gate(
        self, session_id: str, latest_plan_sha256: Optional[str]
    ) -> "tuple[bool, str]":
        """THE gate predicate: may this session apply right now?

        Returns ``(True, "")`` only when an approval exists AND its digest matches the
        current plan. Anything else returns ``(False, <citable reason>)``; a repository
        outage FAILS CLOSED (infrastructure is never applied on uncertainty).
        """
        try:
            if not latest_plan_sha256:
                return (
                    False,
                    f"No tofu plan recorded for session {session_id}; run the plan stage "
                    f"(POST /api/tofu/{session_id}/plan) before applying.",
                )
            approval = await self.get_plan_approval(session_id)
            if approval is None:
                return (
                    False,
                    f"Plan approval required before apply. Review the plan "
                    f"(GET /api/tofu/{session_id}/plan) then approve it "
                    f"(POST /api/tofu/{session_id}/plan/approve).",
                )
            approved = str((approval or {}).get("plan_sha256") or "")
            latest = str(latest_plan_sha256)
            if approved != latest:
                return (
                    False,
                    f"Plan changed since approval (approved sha256 {approved[:12]}…, current "
                    f"sha256 {latest[:12]}…); re-review and re-approve the plan.",
                )
            return (True, "")
        except Exception as exc:  # noqa: BLE001 - fail closed, never crash the caller
            logger.warning(
                "[HUMAN LOOP] plan approval check failed for session %s: %s",
                session_id,
                exc,
            )
            return (
                False,
                f"Plan approval check failed for session {session_id}: {exc}",
            )
