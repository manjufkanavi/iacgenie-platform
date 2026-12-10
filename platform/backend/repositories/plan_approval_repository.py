# SPDX-License-Identifier: MPL-2.0
"""Text-SQL repository for the VFY-2.2 plan approval gate.

Backs the human gate described in docs/TOFU_VERIFY_LOOP_PLAN.md §4.1.1: exactly one
``plan_approvals`` row per tofu session, binding the approver to the SEMANTIC sha256 of
the ``tofu show -json`` document they reviewed. Applying infrastructure without a row
whose ``plan_sha256`` matches the current plan is refused (fail closed).

Deliberately implemented with parameterised :func:`sqlalchemy.text` SQL rather than ORM
models, mirroring :mod:`repositories.tofu_repository`: the gate sits next to the sandbox
boundary and must not drag declarative mappings (and their import-time side effects) along.
Schema is owned by migration ``012_plan_approvals``.
"""

import logging

from typing import Any, Dict, Optional, Tuple

from sqlalchemy import create_engine, text


logger = logging.getLogger(__name__)


def _get_engine() -> Any:
    """Create engine from database settings."""
    from config.database import get_database_settings

    settings = get_database_settings()
    if settings.provider == "postgres":
        url = settings.postgres_async_url.replace(
            "postgresql+asyncpg://", "postgresql://"
        )
    else:
        url = f"sqlite:///{settings.SQLITE_PATH}"
    return create_engine(url, echo=False)


class PlanApprovalRepository:
    """DAO for the ``plan_approvals`` table (one row per session)."""

    def __init__(self, engine: Optional[Any] = None) -> None:
        self._engine = engine if engine is not None else _get_engine()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _query(self, sql: str, params: Optional[Dict[str, Any]] = None) -> "list[Dict[str, Any]]":
        """Run a read-only statement, returning rows as plain dictionaries."""
        try:
            with self._engine.connect() as connection:
                result = connection.execute(text(sql), params or {})
                return [dict(row) for row in result.mappings()]
        except Exception as exc:
            logger.exception("Plan approval query failed: %s", exc)
            raise

    def _execute(
        self, sql: str, params: Optional[Dict[str, Any]] = None
    ) -> Tuple["list[Dict[str, Any]]", int]:
        """Run a write statement in a transaction.

        Returns ``(returned_rows, rowcount)``; rows are populated for statements
        carrying a ``RETURNING`` clause.
        """
        try:
            with self._engine.begin() as connection:
                result = connection.execute(text(sql), params or {})
                rows = (
                    [dict(row) for row in result.mappings()]
                    if result.returns_rows
                    else []
                )
                return rows, result.rowcount
        except Exception as exc:
            logger.exception("Plan approval mutation failed: %s", exc)
            raise

    # ------------------------------------------------------------------
    # Approvals
    # ------------------------------------------------------------------

    def upsert_approval(
        self,
        session_id: str,
        plan_sha256: str,
        approved_by: Optional[str] = None,
        comment: Optional[str] = None,
        plan_run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record (or replace) the approval for a session; returns the stored row."""
        sql = """
            INSERT INTO plan_approvals (
                session_id, plan_sha256, approved_by, comment, plan_run_id, approved_at
            ) VALUES (
                :session_id, :plan_sha256, :approved_by, :comment, :plan_run_id, NOW()
            )
            ON CONFLICT (session_id) DO UPDATE SET
                plan_sha256 = EXCLUDED.plan_sha256,
                approved_by = EXCLUDED.approved_by,
                comment = EXCLUDED.comment,
                plan_run_id = EXCLUDED.plan_run_id,
                approved_at = NOW()
            RETURNING *
        """
        rows, _rowcount = self._execute(
            sql,
            {
                "session_id": session_id,
                "plan_sha256": plan_sha256,
                "approved_by": approved_by,
                "comment": comment,
                "plan_run_id": plan_run_id,
            },
        )
        return rows[0] if rows else {}

    def get_approval(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Fetch the approval row for a session, or ``None`` when absent."""
        sql = "SELECT * FROM plan_approvals WHERE session_id = :session_id"
        rows = self._query(sql, {"session_id": session_id})
        return rows[0] if rows else None

    def revoke(self, session_id: str) -> bool:
        """Withdraw the approval for a session; ``True`` when a row was deleted."""
        sql = "DELETE FROM plan_approvals WHERE session_id = :session_id"
        _rows, rowcount = self._execute(sql, {"session_id": session_id})
        return bool(rowcount)


# ----------------------------------------------------------------------
# Module-level singleton
# ----------------------------------------------------------------------

_plan_approval_repository: Optional[PlanApprovalRepository] = None


def get_plan_approval_repository() -> PlanApprovalRepository:
    """Get (or create) the global plan approval repository singleton."""
    global _plan_approval_repository
    if _plan_approval_repository is None:
        _plan_approval_repository = PlanApprovalRepository()
    return _plan_approval_repository
