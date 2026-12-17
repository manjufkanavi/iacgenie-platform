# SPDX-License-Identifier: MPL-2.0
"""Persisting gate verdicts onto remediation proposals (EVOLUTION-PLAN F7.6).

The gates themselves stay STATELESS (routers/gates.py says so out loud); this
module is the thin seam that fulfils the design's "results attached to the
proposal" clause: one row per gate run in ``gate_results`` (migration 027),
linking a serialised :class:`~services.gates.models.GateReport` to the
``remediation_proposals`` row it judged.

DESIGN RULES
------------
* **BEST EFFORT, NEVER LOAD-BEARING.** Attachment failure (no database in this
  process, table not migrated yet, adapter hiccup) degrades to a disclosed
  descriptor — it NEVER changes a gate verdict and never raises into the API or
  the Celery worker. The report is always returned to the caller regardless.
* **APPEND-ONLY.** A gate rerun INSERTS a fresh row; history is the point
  (F7.13's explainable-denial UX and the F7.8 approval flow both benefit from
  seeing every judgement a proposal accumulated, not just the latest).
* **SOFT LINK.** ``proposal_id`` carries no foreign key — proposals and gate
  runs can be created by different waves/components, and a constraint would
  couple their lifetimes. The index keeps the per-proposal read cheap.
* **LAZY DB EDGE.** The adapter is imported inside the functions (same pattern
  as ``routers/remediation._current_adapter``), so this module stays importable
  — and unit-testable — without a database.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .models import GateReport

logger = logging.getLogger(__name__)

#: Closed vocabulary mirrored by the CHECK constraint in migration 027.
KNOWN_GATES = ("g1", "g2", "g3", "g4", "critique")


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("result_store: app_factory/db_provider unavailable: %s", exc)
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def _run_sql(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    """Call the adapter's query/command verb, awaiting it only if it is awaitable."""
    runner = getattr(adapter, "execute_command", None) if write else getattr(adapter, "execute_query", None)
    if runner is None:
        runner = getattr(adapter, "execute_query", None) if write else getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _flatten_reasons(report: GateReport) -> List[Dict[str, Any]]:
    """Every explainable reason across every check, tagged with its check name."""
    out: List[Dict[str, Any]] = []
    for check in report.checks:
        for reason in check.reasons:
            entry = reason.to_dict()
            entry["check"] = check.check
            out.append(entry)
    return out


def _naive_utc_now() -> datetime:
    """Naive UTC timestamp for TIMESTAMP columns (house practice: no tz games)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


_INSERT_SQL = (
    "INSERT INTO gate_results (id, proposal_id, gate, verdict, reasons_json, report_json, ran_at) "
    "VALUES (%(id)s, %(proposal_id)s, %(gate)s, %(verdict)s, %(reasons_json)s, %(report_json)s, %(ran_at)s)"
)

_SELECT_SQL = (
    "SELECT id, proposal_id, gate, verdict, reasons_json, report_json, ran_at "
    "FROM gate_results WHERE proposal_id = %(proposal_id)s ORDER BY ran_at ASC"
)


async def attach_gate_report(
    report: GateReport,
    *,
    proposal_id: Optional[str] = None,
    adapter: Any = None,
) -> Dict[str, Any]:
    """ATTACH a gate report to a proposal; returns a disclosure descriptor.

    ``{"attached": True, "result_id": ...}`` on success. Every failure path
    returns ``{"attached": False, "reason": ...}`` naming WHAT is missing —
    silence here would be indistinguishable from a successful write.
    """
    if not proposal_id or not str(proposal_id).strip():
        return {"attached": False, "reason": "no proposal_id supplied — the report is returned but not persisted"}
    proposal_id = str(proposal_id).strip()
    db = adapter if adapter is not None else _current_adapter()
    if db is None:
        return {"attached": False, "reason": "database unavailable in this process — gate verdict unchanged"}

    result_id = uuid.uuid4().hex
    params = {
        "id": result_id,
        "proposal_id": proposal_id,
        "gate": report.gate,
        "verdict": report.verdict.value,
        "reasons_json": json.dumps(_flatten_reasons(report), default=str),
        "report_json": json.dumps(report.to_dict(), default=str),
        "ran_at": _naive_utc_now(),
    }
    try:
        await _run_sql(db, _INSERT_SQL, params, write=True)
    except Exception as exc:  # noqa: BLE001 - attachment is best effort by definition
        detail = str(exc)
        lowered = detail.lower()
        if "gate_results" in lowered and ("does not exist" in lowered or "undefinedtable" in lowered.replace(" ", "")):
            reason = "gate_results table not migrated yet (migration 027) — gate verdict unchanged"
        else:
            reason = f"gate_results insert failed: {detail[:400]}"
        logger.warning("result_store: attachment to proposal %s degraded: %s", proposal_id, reason)
        return {"attached": False, "reason": reason}
    logger.info("result_store: attached %s report to proposal %s (row %s)", report.gate, proposal_id, result_id)
    descriptor: Dict[str, Any] = {
        "attached": True,
        "result_id": result_id,
        "proposal_id": proposal_id,
        "gate": report.gate,
    }

    # F7.10: every gate attachment is a chance for the autonomy engine to tip
    # an ELIGIBLE proposal over (the last gate to land decides). Best effort by
    # definition — the engine never raises and a declined evaluation changes
    # nothing here; the descriptor merely discloses what happened.
    try:
        from services.remediation import autonomy as autonomy_engine

        auto = await autonomy_engine.maybe_auto_approve(proposal_id, adapter=db)
        if auto.get("auto_approved"):
            logger.info(
                "result_store: autonomy engine auto-approved proposal %s after %s gate",
                proposal_id,
                report.gate,
            )
        descriptor["auto_approval"] = auto
    except Exception as exc:  # noqa: BLE001 - attachment must never spoil gates
        logger.warning("result_store: autonomy evaluation degraded for %s: %s", proposal_id, exc)
        descriptor["auto_approval"] = {"auto_approved": False, "reason": f"error: {exc}"[:200]}
    return descriptor


async def fetch_gate_results(proposal_id: str, *, adapter: Any = None) -> List[Dict[str, Any]]:
    """Every gate judgement accumulated for a proposal, oldest first (best effort)."""
    db = adapter if adapter is not None else _current_adapter()
    if db is None or not str(proposal_id or "").strip():
        return []
    try:
        result = await _run_sql(db, _SELECT_SQL, {"proposal_id": str(proposal_id).strip()})
    except Exception as exc:  # noqa: BLE001 - reads degrade to "nothing visible"
        logger.warning("result_store: fetch for proposal %s failed: %s", proposal_id, exc)
        return []
    rows = result if isinstance(result, (list, tuple)) else []
    out: List[Dict[str, Any]] = []
    for row in rows:
        if isinstance(row, dict):
            entry = dict(row)
        else:
            # T14 (kanban t_c9685858): the live adapter hands back sqlalchemy
            # Rows whose ``_mapping`` is NOT a dict; dropping every non-dict row
            # made ALL gate verdicts invisible downstream (GATES_PENDING forever).
            mapping = getattr(row, "_mapping", None)
            if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
                entry = dict(mapping)
            else:
                continue
        for column in ("reasons_json", "report_json"):
            raw = entry.get(column)
            try:
                entry[column[:-5]] = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                entry[column[:-5]] = None
            entry.pop(column, None)
        ran_at = entry.get("ran_at")
        entry["ran_at"] = ran_at.isoformat() if isinstance(ran_at, datetime) else ran_at
        out.append(entry)
    return out