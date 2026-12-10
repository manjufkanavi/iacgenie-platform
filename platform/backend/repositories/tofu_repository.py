# SPDX-License-Identifier: MPL-2.0
"""Text-SQL repository for OpenTofu stage run persistence.

Backing store for the VFY-1.1 repair node: every OpenTofu stage invocation
(``init`` / ``validate`` / ``plan`` / ``apply`` / ``destroy``) gets a row in
``tofu_runs`` together with the artifact rows pointing at its MinIO objects.

Deliberately implemented with parameterised :func:`sqlalchemy.text` SQL rather
than ORM models: the repair loop sits right next to the sandbox boundary and
must not drag declarative mappings (and their import-time side effects) along.
Schema is owned by migration ``009_tofu_stage_persistence``.
"""

import json

import logging

from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import create_engine, text


logger = logging.getLogger(__name__)

#: Artifact kinds accepted by :meth:`TofuRunRepository.add_artifact`. Mirrors
#: the CHECK constraint on ``tofu_artifacts.kind``.
ARTIFACT_KINDS = frozenset({"plan", "state", "log", "tfplan"})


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


class TofuRunRepository:
    """DAO for ``tofu_runs`` and ``tofu_artifacts``."""

    def __init__(self, engine: Optional[Any] = None) -> None:
        self._engine = engine if engine is not None else _get_engine()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _query(
        self, sql: str, params: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """Run a read-only statement, returning rows as plain dictionaries."""
        try:
            with self._engine.connect() as connection:
                result = connection.execute(text(sql), params or {})
                return [dict(row) for row in result.mappings()]
        except Exception as exc:
            logger.exception("Tofu run query failed: %s", exc)
            raise

    def _execute(
        self, sql: str, params: Optional[Dict[str, Any]] = None
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Run a write statement in a transaction.

        Returns ``(returned_rows, rowcount)``; rows are populated for
        statements carrying a ``RETURNING`` clause.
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
            logger.exception("Tofu run mutation failed: %s", exc)
            raise

    @staticmethod
    def _serialize_diagnostics(diagnostics: Optional[Any]) -> Optional[str]:
        """JSON-encode diagnostics so PostgreSQL stores them as ``jsonb``."""
        if diagnostics is None:
            return None
        return json.dumps(diagnostics)

    @staticmethod
    def _isoformat(value: Any) -> Optional[str]:
        """Render a DB timestamp (or anything ISO-aware) as a string."""
        if value is None:
            return None
        isoformat = getattr(value, "isoformat", None)
        if callable(isoformat):
            return str(isoformat())
        return str(value)

    # ------------------------------------------------------------------
    # Run lifecycle
    # ------------------------------------------------------------------

    def create_run(
        self,
        session_id: str,
        stage: str,
        attempt: int = 1,
        status: str = "running",
        exit_code: Optional[int] = None,
        duration_ms: Optional[int] = None,
        diagnostics: Optional[Any] = None,
        stdout_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Insert a new stage run and return ``{"id", "created_at"}``."""
        sql = """
            INSERT INTO tofu_runs (
                session_id, stage, attempt, status,
                exit_code, duration_ms, diagnostics_json, stdout_ref
            ) VALUES (
                :session_id, :stage, :attempt, :status,
                :exit_code, :duration_ms, :diagnostics, :stdout_ref
            )
            RETURNING id, created_at
        """
        rows, _rowcount = self._execute(
            sql,
            {
                "session_id": session_id,
                "stage": stage,
                "attempt": attempt,
                "status": status,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "diagnostics": self._serialize_diagnostics(diagnostics),
                "stdout_ref": stdout_ref,
            },
        )
        row = rows[0] if rows else {}
        return {
            "id": str(row["id"]) if row.get("id") is not None else "",
            "created_at": self._isoformat(row.get("created_at")),
        }

    def finish_run(
        self,
        run_id: str,
        status: str,
        exit_code: Optional[int] = None,
        duration_ms: Optional[int] = None,
        diagnostics: Optional[Any] = None,
        stdout_ref: Optional[str] = None,
    ) -> bool:
        """Close out a run; omitted fields keep their previous values."""
        sql = """
            UPDATE tofu_runs
            SET status = :status,
                exit_code = COALESCE(:exit_code, exit_code),
                duration_ms = COALESCE(:duration_ms, duration_ms),
                diagnostics_json = CASE
                    WHEN :diag IS NOT NULL THEN CAST(:diag AS JSONB)
                    ELSE diagnostics_json
                END,
                stdout_ref = COALESCE(:stdout_ref, stdout_ref)
            WHERE id = :run_id
        """
        _rows, rowcount = self._execute(
            sql,
            {
                "run_id": run_id,
                "status": status,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "diag": self._serialize_diagnostics(diagnostics),
                "stdout_ref": stdout_ref,
            },
        )
        return bool(rowcount)

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single run by identifier, or ``None`` when absent."""
        sql = "SELECT * FROM tofu_runs WHERE id = :run_id"
        rows = self._query(sql, {"run_id": run_id})
        return rows[0] if rows else None

    def latest_run(
        self,
        session_id: str,
        stage: str,
        status: str = "success",
    ) -> Optional[Dict[str, Any]]:
        """Newest run for (session, stage, status), or None. Oldest-of-newest ties impossible:
        ORDER BY created_at DESC, id DESC LIMIT 1."""
        sql = """
            SELECT * FROM tofu_runs
            WHERE session_id = :session_id
              AND stage = :stage
              AND status = :status
            ORDER BY created_at DESC, id DESC LIMIT 1
        """
        rows = self._query(
            sql,
            {"session_id": session_id, "stage": stage, "status": status},
        )
        return rows[0] if rows else None

    def list_runs(
        self,
        session_id: str,
        stage: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """List runs for a session oldest-first, optionally filtered by stage."""
        predicates = ["session_id = :session_id"]
        params: Dict[str, Any] = {"session_id": session_id, "limit": limit}
        if stage:
            predicates.append("stage = :stage")
            params["stage"] = stage
        sql = (
            "SELECT * FROM tofu_runs WHERE "
            + " AND ".join(predicates)
            + " ORDER BY created_at ASC LIMIT :limit"
        )
        return self._query(sql, params)

    # ------------------------------------------------------------------
    # Artifacts
    # ------------------------------------------------------------------

    def add_artifact(
        self,
        run_id: str,
        kind: str,
        minio_key: str,
        size: Optional[int] = None,
        sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Attach an artifact to a run; raises ``ValueError`` on bad kind."""
        if kind not in ARTIFACT_KINDS:
            raise ValueError(
                f"Invalid artifact kind {kind!r}; expected one of "
                f"{sorted(ARTIFACT_KINDS)}"
            )
        sql = """
            INSERT INTO tofu_artifacts (
                run_id, kind, minio_key, size, sha256
            ) VALUES (
                :run_id, :kind, :minio_key, :size, :sha256
            )
            RETURNING id
        """
        rows, _rowcount = self._execute(
            sql,
            {
                "run_id": run_id,
                "kind": kind,
                "minio_key": minio_key,
                "size": size,
                "sha256": sha256,
            },
        )
        row = rows[0] if rows else {}
        return {"id": str(row["id"]) if row.get("id") is not None else ""}

    def list_artifacts(self, run_id: str) -> List[Dict[str, Any]]:
        """List artifacts attached to a run oldest-first."""
        sql = (
            "SELECT * FROM tofu_artifacts WHERE run_id = :run_id "
            "ORDER BY created_at ASC"
        )
        return self._query(sql, {"run_id": run_id})


# ----------------------------------------------------------------------
# Module-level singleton
# ----------------------------------------------------------------------

_tofu_repository: Optional[TofuRunRepository] = None


def get_tofu_repository() -> TofuRunRepository:
    """Get (or create) the global tofu repository singleton."""
    global _tofu_repository
    if _tofu_repository is None:
        _tofu_repository = TofuRunRepository()
    return _tofu_repository
