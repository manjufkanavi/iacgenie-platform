# SPDX-License-Identifier: MPL-2.0
"""Ordered cross-layer remediation chains (card P4.3).

When BOTH drift lanes fire for one MIXED stack - a Layer-A infra event
(``aws_instance.web``, ``source='tofu'``) AND a Layer-B config event
(``/etc/nginx/nginx.conf``, ``source='ansible'`` whose ``target_refs`` name
that address) - today's remediation runs as two INDEPENDENT lanes with no
ordering: converging config on a host that is about to be replaced is wasted
or wrong work. This module consumes the P4.2 correlation signal so ONE human
approval executes the deterministic ordered chain:

    infra_apply  ->  cm_converge  ->  cm_verify

with halt-on-failure between steps and per-step observability.

NO MIGRATION: a chain is NOT a new entity. Its three steps map onto existing
durable rows - the unchanged ``remediation_proposals`` row (infra step), NEW
``cm_runs`` rows carrying ``mechanism='drift_ordered_remediation'`` +
``source_event_id`` (the CM steps, ``cm_runs.mechanism`` is an unconstrained
VARCHAR(64) since migration 020), and ``audit_logs`` entries under
``resource_type='remediation_chain'``. Chain identity is a uuid4 hex generated
at approval time; NO FRONTEND change; NO LLM anywhere in ordering logic.

MECHANISM VOCABULARY (documented here because this is where the value is
minted and where chain status is read back from): ``drift_ordered_remediation``
joins ``drift_remediate`` as provenance labels in ``cm_runs.mechanism``. Any
query reading mechanism values (GET /api/cm/{project}/runs, audits) should know
both spellings exist.

REUSE CONTRACT
--------------
* The infra step DELEGATES VERBATIM to :func:`apply_executor.execute_proposal_apply`
  - its full ten-step safety story (triad capture, verified diff write, guarded
  apply, guarded status flip). ``apply_executor.py`` is NEVER modified; halting
  is a property of THIS driver, which simply stops calling.
* The CM steps reuse :func:`cm_runner.execute_cm_run` in-process (the same
  entry point ``launch_inline_run`` and the ``cm_converge`` Celery task reach),
  with the binding-resolution rules CLONED from ``routers/cm.py``'s remediate
  endpoint via read-only SQL - routers cannot be imported into the worker path
  (house rule). The verify run rides ``execute_cm_run``'s automatic
  ``_normalize_verify_drift`` feed, refreshing the drift inbox for free.
* Trigger detection reuses P4.2's PURE primitives
  (:func:`services.drift.inbox.derive_causal_annotations`) instead of
  reinventing causality. Infra events are matched STRICTLY as ``source='tofu'``
  (``SOURCE_TOFU``), consistent with the inbox candidates SQL; legacy fixture
  values like ``'tofu-refresh'`` will NOT correlate - same semantics as the
  inbox, not a new hole.
* ``drift_event_lookup.DRIFT_EVENT_COLUMNS`` is deliberately NOT widened (three
  consumers depend on its shape); this module owns a column-explicit query that
  includes ``target_refs``/``component_id``.

ROLLBACK POSTURE (honest v1 story)
----------------------------------
The chain NEVER consumes, marks or duplicates the pre_apply triad captured by
the infra step - ``rollback_proposal`` keeps working after a completed chain.
CM steps have no triad machinery anywhere in the platform; their undo is
"another converge" via the existing CM lane, and every CM step is individually
attributable through its ``cm_runs`` row + chain audit entries. A chain-level
rollback verb is deferred to a follow-up card.

NEVER RAISES: both public functions return disclosed summaries/plans and
contain every fault, mirroring the ``apply_executor`` containment doctrine.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from functools import cmp_to_key
from typing import Any, Dict, List, Mapping, Optional, Sequence

from services.audit import AUDIT_INSERT_SQL_PSYCOPG
from services.cm_runner import STATUS_SUCCEEDED, execute_cm_run
from services.drift.events import SOURCE_TOFU
from services.drift.inbox import derive_causal_annotations
from services.remediation.apply_executor import execute_proposal_apply

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Audit action vocabulary (resource_type is always RESOURCE_TYPE_CHAIN except
#: remediation.chain.approved, written by routers/approvals at approval time).
ACTION_CHAIN_APPROVED = "remediation.chain.approved"
ACTION_CHAIN_STEP_COMPLETED = "remediation.chain.step_completed"
ACTION_CHAIN_STEP_FAILED = "remediation.chain.step_failed"
ACTION_CHAIN_HALTED = "remediation.chain.halted"
ACTION_CHAIN_COMPLETED = "remediation.chain.completed"

RESOURCE_TYPE_CHAIN = "remediation_chain"

#: Provenance label stamped on every chain-created ``cm_runs`` row (an
#: unconstrained VARCHAR since migration 020 - no migration needed; see module
#: docstring for the full mechanism vocabulary).
MECHANISM_ORDERED = "drift_ordered_remediation"

#: created_by attribution for chain-created runs (distinct from any human id).
CREATED_BY_CHAIN = "remediation-chain"

#: Fallback actor for chain audits when the proposal row carries no approver.
DEFAULT_ACTOR = "remediation_chain_apply"

#: The deterministic step order. Backend-only, no LLM: infra strictly before
#: converge, converge strictly before verify; halt downstream on any failure.
CHAIN_STEPS = ("infra_apply", "cm_converge", "cm_verify")

#: Config events in these statuses still merit remediation (waived/dismissed/
#: resolved ones do NOT join a chain - nobody wants them fixed).
ACTIONABLE_EVENT_STATUSES = ("open", "acknowledged", "snoozed")

#: Layer-B sources that carry config drift (mirrors services/drift/cm_events).
CM_SOURCES = ("ansible", "chef", "puppet")

#: Structured refusal codes cloned from routers/cm.py's remediate endpoint
#: (the module cannot import routers into the worker path - house rule).
REFUSAL_NO_BINDINGS = "CM_NO_ENABLED_BINDINGS"
REFUSAL_BINDING_UNRESOLVED = "REMEDIATE_BINDING_UNRESOLVED"


# ---------------------------------------------------------------------------
# SQL (column-explicit, named parameters, own copies - nothing shared is widened)
# ---------------------------------------------------------------------------

#: The anchor event with the P4.1 correlation columns. OWN projection: do NOT
#: widen drift_event_lookup.DRIFT_EVENT_COLUMNS (three consumers depend on it).
_FIND_CHAIN_EVENT_SQL = (
    "SELECT id, project_id, workspace_id, source, status, resource_address, "
    "component_id, target_refs, detected_at FROM drift_events "
    "WHERE id = %(event_id)s"
)

#: Candidate Layer-B config events for one project. Window/address filtering is
#: delegated to the PURE inbox primitives (identical causality semantics).
_LIST_CONFIG_CANDIDATES_SQL = (
    "SELECT id, project_id, source, status, target_refs, detected_at "
    "FROM drift_events WHERE project_id = %(project_id)s AND source <> 'tofu' "
    "ORDER BY detected_at DESC"
)

#: Candidate Layer-A infra events (STRICT source='tofu' - see module docstring).
_LIST_INFRA_CANDIDATES_SQL = (
    "SELECT id, project_id, source, resource_address, detected_at "
    "FROM drift_events WHERE project_id = %(project_id)s AND source = 'tofu' "
    "ORDER BY detected_at DESC"
)

#: The proposal row the chain needs (minimal, own projection).
_FIND_CHAIN_PROPOSAL_SQL = (
    "SELECT id, project_id, drift_event_id, status, approved_by, updated_at "
    "FROM remediation_proposals WHERE id = %(proposal_id)s"
)

#: Enabled bindings for a project - CLONE of routers/cm.py's _LIST_INVENTORY_SQL
#: (read-only reuse; routers are not importable from the worker path).
_LIST_CHAIN_BINDINGS_SQL = (
    "SELECT id, name, cm_type, inventory FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND enabled = TRUE ORDER BY name"
)

#: Chain-run INSERT: column set mirrors routers/cm.py's _INSERT_RUN_SQL exactly
#: (celery_task_id stays NULL - the chain executes in-process, never dispatches).
_INSERT_CHAIN_RUN_SQL = (
    "INSERT INTO cm_runs (id, project_id, binding_id, kind, mechanism, status, "
    "celery_task_id, created_by, target_host, source_event_id) "
    "VALUES (%(id)s, %(project_id)s, %(binding_id)s, %(kind)s, %(mechanism)s, "
    "%(status)s, %(celery_task_id)s, %(created_by)s, %(target_host)s, "
    "%(source_event_id)s) RETURNING id"
)

#: Canonical audit INSERT (same posture as apply_executor/approvals: org_id NULL
#: until callers grow tenancy awareness).
_INSERT_AUDIT_FALLBACK_SQL = AUDIT_INSERT_SQL_PSYCOPG


# ---------------------------------------------------------------------------
# Driver plumbing (tolerant clones from apply_executor - never SELECT *)
# ---------------------------------------------------------------------------


def _rows(result: Any) -> List[Any]:
    """Normalize whatever the driver returned into a list of rows."""
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    fetch_all = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


def _row_map(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    """Map one driver row onto ``columns`` whatever shape arrived."""
    if row is None:
        return {column: None for column in columns}
    if isinstance(row, Mapping):
        return {column: row.get(column) for column in columns}
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return {column: mapping.get(column) for column in columns}
    keys = getattr(row, "keys", None)
    if callable(keys):
        try:
            as_dict = {str(key): row[key] for key in keys()}
            return {column: as_dict.get(column) for column in columns}
        except Exception:  # noqa: BLE001 - fall through to positional handling
            pass
    if isinstance(row, (list, tuple)):
        return {
            column: (row[position] if position < len(row) else None)
            for position, column in enumerate(columns)
        }
    return {column: None for column in columns}


async def _query(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if write:
        runner = getattr(adapter, "execute_command", None) or getattr(adapter, "execute_query", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _naive_utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _write_audit(
    adapter: Any,
    *,
    user_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    details: Dict[str, Any],
) -> bool:
    """Typed ``create_audit_log`` when present, raw INSERT otherwise. Never raises.

    Clone of the apply_executor precedent (importing routers into the worker
    path would drag FastAPI in - house rule).
    """
    try:
        creator: Any = getattr(adapter, "create_audit_log", None)
        if callable(creator):
            result = creator(
                user_id,
                {
                    "action": action,
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "details": details,
                },
            )
            if hasattr(result, "__await__"):
                await result
            return True
        await _query(
            adapter,
            _INSERT_AUDIT_FALLBACK_SQL,
            {
                "id": str(uuid.uuid4()),
                "user_id": user_id,
                "org_id": None,
                "action": action,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "details": json.dumps(details, default=str),
                "ip_address": None,
                "user_agent": None,
                "created_at": _naive_utc_now(),
            },
            write=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - audit failure is a fact to report
        logger.error("chain_executor: failed to write audit %s for %s: %s", action, resource_id, exc)
        return False


# ---------------------------------------------------------------------------
# Tolerant parsing helpers
# ---------------------------------------------------------------------------


def _parse_moment(value: Any) -> Optional[datetime]:
    """Tolerant timestamp coercion (mirror of services/drift/inbox._parse_moment).

    Junk returns None; callers rank None timestamps LAST, never crash.
    """
    if value is None:
        return None
    moment = value
    if isinstance(moment, str):
        text = moment.strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(moment, datetime):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _rank_desc(left: Dict[str, Any], right: Dict[str, Any]) -> int:
    """Advisory ranking for config events: newest ``detected_at`` first, ties
    break on the lexicographically GREATEST id (the inbox's own ordering), junk
    timestamps sink to the bottom. Fully deterministic, JSONB-order independent.
    """
    left_time = _parse_moment(left.get("detected_at"))
    right_time = _parse_moment(right.get("detected_at"))
    if left_time != right_time:
        if left_time is None:
            return 1
        if right_time is None:
            return -1
        return -1 if left_time > right_time else 1
    left_id = str(left.get("id") or "")
    right_id = str(right.get("id") or "")
    if left_id < right_id:
        return 1
    return -1 if left_id > right_id else 0


# ---------------------------------------------------------------------------
# Trigger detection
# ---------------------------------------------------------------------------

_ANCHOR_COLUMNS = (
    "id",
    "project_id",
    "workspace_id",
    "source",
    "status",
    "resource_address",
    "component_id",
    "target_refs",
    "detected_at",
)
_CONFIG_COLUMNS = ("id", "project_id", "source", "status", "target_refs", "detected_at")
_INFRA_COLUMNS = ("id", "project_id", "source", "resource_address", "detected_at")


def _decode_target_refs(value: Any) -> Optional[Dict[str, Any]]:
    """``target_refs`` arrives as dict (JSONB drivers) or JSON text; junk => None."""
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _is_actionable_config(row: Dict[str, Any]) -> bool:
    status = str(row.get("status") or "").strip().lower()
    if status not in ACTIONABLE_EVENT_STATUSES:
        return False
    refs = _decode_target_refs(row.get("target_refs"))
    return bool(refs)


async def _fetch_config_candidates(adapter: Any, project_id: str) -> List[Dict[str, Any]]:
    rows = _rows(await _query(adapter, _LIST_CONFIG_CANDIDATES_SQL, {"project_id": project_id}))
    candidates = [_row_map(row, _CONFIG_COLUMNS) for row in rows]
    return [c for c in candidates if _is_actionable_config(c)]


async def _fetch_infra_candidates(adapter: Any, project_id: str) -> List[Dict[str, Any]]:
    rows = _rows(await _query(adapter, _LIST_INFRA_CANDIDATES_SQL, {"project_id": project_id}))
    return [_row_map(row, _INFRA_COLUMNS) for row in rows]


async def plan_chain(adapter: Any, proposal_row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Derive the ordered chain for one proposal anchor, or ``None`` (single-lane).

    Deterministic and backend-only; reuses P4.2's PURE causality primitives so
    the chain fires on EXACTLY the same correlation the grouped inbox shows.
    Tolerant of junk cells in every direction (never raises - enrichment
    doctrine): a missing anchor, null ``target_refs`` or garbage timestamps all
    degrade to ``None`` (= behave exactly as today's single lane).

    Returns ``{infra_event_id, primary_config_event_id, config_event_ids[],
    cm_tool_hint, workspace_id}``. Multiple correlated config events map to ONE
    converge run (they share the binding/tool); the full matched set is
    disclosed in the approval audit details.
    """
    try:
        event_id = str((proposal_row or {}).get("drift_event_id") or "").strip()
        if not event_id:
            return None
        anchor_rows = _rows(await _query(adapter, _FIND_CHAIN_EVENT_SQL, {"event_id": event_id}))
        if not anchor_rows:
            return None
        anchor = _row_map(anchor_rows[0], _ANCHOR_COLUMNS)
        source = str(anchor.get("source") or "").strip().lower()
        project_id = anchor.get("project_id")
        if not project_id or not anchor.get("id"):
            return None

        infra_view: Optional[Dict[str, Any]] = None
        views: List[Dict[str, Any]] = []

        if source == SOURCE_TOFU:
            # STRICT source='tofu' matching (see module docstring / Risks #5).
            if str(anchor.get("status") or "").strip().lower() not in ACTIONABLE_EVENT_STATUSES:
                return None
            infra_view = dict(anchor)
            views = await _fetch_config_candidates(adapter, str(project_id))
        elif source in CM_SOURCES:
            if str(anchor.get("status") or "").strip().lower() not in ACTIONABLE_EVENT_STATUSES:
                return None
            infra_candidates = await _fetch_infra_candidates(adapter, str(project_id))
            annotations = derive_causal_annotations([anchor], infra_candidates)
            annotation = annotations.get(str(anchor.get("id")))
            if not annotation:
                return None
            winner_id = str(annotation.get("infra_event_id") or "")
            infra_view = next(
                (c for c in infra_candidates if str(c.get("id")) == winner_id), None
            )
            if infra_view is None:
                return None
            # Sibling collection: cover the WHOLE correlated group, not just the
            # anchor - other config events pointing at the same infra cause join.
            views = await _fetch_config_candidates(adapter, str(project_id))
            if not any(str(v.get("id")) == str(anchor.get("id")) for v in views):
                views.append(dict(anchor))
        else:
            # Neither layer (e.g. a hand-stamped source): no chain exists.
            return None

        if not views:
            return None
        annotations = derive_causal_annotations(views, [infra_view])
        annotated = [v for v in views if annotations.get(str(v.get("id") or ""))]
        if not annotated:
            return None
        annotated.sort(key=cmp_to_key(_rank_desc))

        config_ids: List[str] = []
        for view in annotated:
            event_id_str = str(view.get("id") or "")
            if event_id_str and event_id_str not in config_ids:
                config_ids.append(event_id_str)
        if not config_ids:
            return None

        primary_id = config_ids[0]
        primary_source = ""
        for view in annotated:
            if str(view.get("id") or "") == primary_id:
                primary_source = str(view.get("source") or "").strip().lower()
                break

        return {
            "infra_event_id": str(infra_view.get("id") or ""),
            "primary_config_event_id": primary_id,
            "config_event_ids": config_ids,
            "cm_tool_hint": primary_source,
            "workspace_id": str(anchor.get("workspace_id") or ""),
        }
    except Exception as exc:  # noqa: BLE001 - derivation degrades to single-lane
        logger.warning("chain_executor: plan derivation degraded: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Binding resolution (CLONE of routers/cm.py remediate's selection rules)
# ---------------------------------------------------------------------------


def _resolve_binding(bindings: List[Dict[str, Any]], cm_tool_hint: str) -> Dict[str, Any]:
    """Mirror routers/cm.py's remediate selection: exact ``cm_type`` match wins;
    a single enabled binding needs no type match; anything else is UNRESOLVED
    (structured refusal, never a guess). Raises KeyError('unresolved') carrying
    the refusal code - the caller turns it into a HALT.
    """
    if not bindings:
        raise KeyError(REFUSAL_NO_BINDINGS)
    hint = str(cm_tool_hint or "").strip().lower()
    typed = [b for b in bindings if str(b.get("cm_type") or "").strip().lower() == hint]
    if len(typed) == 1:
        return typed[0]
    if len(bindings) == 1:
        return bindings[0]
    raise KeyError(REFUSAL_BINDING_UNRESOLVED)


# ---------------------------------------------------------------------------
# Ordered execution
# ---------------------------------------------------------------------------


async def _load_chain_proposal(adapter: Any, proposal_id: str) -> Optional[Dict[str, Any]]:
    rows = _rows(await _query(adapter, _FIND_CHAIN_PROPOSAL_SQL, {"proposal_id": proposal_id}))
    if not rows:
        return None
    return _row_map(
        rows[0], ("id", "project_id", "drift_event_id", "status", "approved_by", "updated_at")
    )


async def _insert_chain_run(
    adapter: Any,
    *,
    project_id: str,
    binding_id: str,
    kind: str,
    source_event_id: str,
) -> str:
    """Persist ONE chain-created ``cm_runs`` row (queued, in-process execution).

    Column set mirrors routers/cm.py's ``_insert_run``; ``celery_task_id`` stays
    NULL because the chain awaits ``execute_cm_run`` directly (halt semantics
    need the settled verdict synchronously).
    """
    run_id = uuid.uuid4().hex
    await _query(
        adapter,
        _INSERT_CHAIN_RUN_SQL,
        {
            "id": run_id,
            "project_id": project_id,
            "binding_id": binding_id,
            "kind": kind,
            "mechanism": MECHANISM_ORDERED,
            "status": "queued",
            "celery_task_id": None,
            "created_by": CREATED_BY_CHAIN,
            "target_host": None,
            "source_event_id": source_event_id,
        },
        write=True,
    )
    return run_id


async def execute_chain(
    adapter: Any,
    proposal_id: str,
    *,
    chain_id: str,
    runner: Any = None,
    workspace_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute ONE approved ordered chain end-to-end. NEVER raises.

    Sequence (deterministic, backend-only): re-derive the plan (stale =>
    SKIPPED, never a DIFFERENT chain than approved) -> infra_apply (delegates
    verbatim to ``execute_proposal_apply``) -> cm_converge -> cm_verify. Any
    step failure HALTS everything downstream: downstream ``cm_runs`` rows are
    NEVER inserted and ``execute_cm_run`` is NEVER called for them.

    Returns the per-step summary (also the Celery task's return value)::

        {"chain_id": ..., "proposal_id": ..., "status": "completed|halted|skipped",
         "steps": [{"step": "infra_apply", "status": ..., "artifact_id": ...},
                   {"step": "cm_converge", "status": ..., "run_id": ...},
                   {"step": "cm_verify", "status": ..., "run_id": ...}]}
    """
    pid = str(proposal_id or "").strip()
    cid = str(chain_id or "").strip()
    steps: List[Dict[str, Any]] = [{"step": name, "status": "skipped"} for name in CHAIN_STEPS]
    summary: Dict[str, Any] = {
        "chain_id": cid,
        "proposal_id": pid,
        "status": "skipped",
        "steps": steps,
    }
    try:
        if not pid or not cid:
            summary["error"] = "missing proposal_id or chain_id"
            return summary

        proposal = await _load_chain_proposal(adapter, pid)
        actor = str((proposal or {}).get("approved_by") or DEFAULT_ACTOR)
        if proposal is None:
            summary["error"] = "proposal row not found"
            return summary
        project_id = str(proposal.get("project_id") or "")

        async def halt(*, failed_step: Optional[str], reason: str, error: str = "") -> Dict[str, Any]:
            """Mark every downstream step halted, audit, and return the summary."""
            if failed_step is not None:
                idx = CHAIN_STEPS.index(failed_step)
                for step in steps[idx:]:
                    if step["step"] != failed_step:
                        step["status"] = "halted"
            await _write_audit(
                adapter,
                user_id=actor,
                action=ACTION_CHAIN_HALTED,
                resource_type=RESOURCE_TYPE_CHAIN,
                resource_id=cid,
                details={
                    "proposal_id": pid,
                    "project_id": project_id,
                    "reason": reason,
                    "failed_step": failed_step,
                    "error": error[:2000],
                },
            )
            summary["status"] = "halted"
            summary["error"] = error or reason
            return summary

        # -- 0) Re-derive the plan at EXECUTION time --------------------------
        # The chain task must NEVER execute a different chain than the one
        # approved: if derivation now yields nothing (event resolved/waived/
        # vanished between approve and execute), skip loudly.
        plan = await plan_chain(adapter, proposal)
        if plan is None:
            await _write_audit(
                adapter,
                user_id=actor,
                action=ACTION_CHAIN_HALTED,
                resource_type=RESOURCE_TYPE_CHAIN,
                resource_id=cid,
                details={
                    "proposal_id": pid,
                    "project_id": project_id,
                    "reason": "chain_unavailable_at_execution",
                    "failed_step": None,
                    "error": "",
                },
            )
            summary["status"] = "skipped"
            summary["error"] = "chain_unavailable_at_execution"
            return summary

        primary_event = str(plan.get("primary_config_event_id") or "")
        cm_tool_hint = str(plan.get("cm_tool_hint") or "")

        # -- 1) infra_apply: DELEGATE VERBATIM (apply_executor untouched) -----
        result = await execute_proposal_apply(
            adapter, pid, runner=runner, workspace_root=workspace_root
        )
        infra_status = str((result or {}).get("status") or "")
        if infra_status == "applied":
            steps[0]["status"] = "applied"
            artifact_id = str((result or {}).get("artifact_id") or "") or None
            if artifact_id:
                steps[0]["artifact_id"] = artifact_id
            await _write_audit(
                adapter,
                user_id=actor,
                action=ACTION_CHAIN_STEP_COMPLETED,
                resource_type=RESOURCE_TYPE_CHAIN,
                resource_id=cid,
                details={
                    "proposal_id": pid,
                    "project_id": project_id,
                    "step": "infra_apply",
                    "artifact_id": artifact_id,
                },
            )
        else:
            steps[0]["status"] = "failed" if infra_status == "failed" else (infra_status or "failed")
            await _write_audit(
                adapter,
                user_id=actor,
                action=ACTION_CHAIN_STEP_FAILED,
                resource_type=RESOURCE_TYPE_CHAIN,
                resource_id=cid,
                details={
                    "proposal_id": pid,
                    "project_id": project_id,
                    "step": "infra_apply",
                    "error": str((result or {}).get("error") or "")[:2000],
                },
            )
            return await halt(
                failed_step="infra_apply",
                reason="infra_apply_failed",
                error=str((result or {}).get("error") or f"apply status={infra_status or 'unknown'}"),
            )

        # -- 2) cm_converge: clone routers/cm.py binding rules, in-process ----
        try:
            binding_rows = _rows(
                await _query(adapter, _LIST_CHAIN_BINDINGS_SQL, {"project_id": project_id})
            )
            bindings = [
                _row_map(row, ("id", "name", "cm_type", "inventory")) for row in binding_rows
            ]
            binding = _resolve_binding(bindings, cm_tool_hint)
        except KeyError as exc:  # structured refusal code (never a guess)
            code = str(exc.args[0]) if exc.args else REFUSAL_BINDING_UNRESOLVED
            steps[1]["status"] = "failed"
            steps[1]["refusal_code"] = code
            await _write_audit(
                adapter,
                user_id=actor,
                action=ACTION_CHAIN_STEP_FAILED,
                resource_type=RESOURCE_TYPE_CHAIN,
                resource_id=cid,
                details={
                    "proposal_id": pid,
                    "project_id": project_id,
                    "step": "cm_converge",
                    "code": code,
                },
            )
            return await halt(
                failed_step="cm_converge",
                reason=f"binding_unresolved:{code}",
                error=f"cannot resolve CM binding ({code})",
            )

        converge_run_id = await _insert_chain_run(
            adapter,
            project_id=project_id,
            binding_id=str(binding.get("id") or ""),
            kind="converge",
            source_event_id=primary_event,
        )
        steps[1]["run_id"] = converge_run_id
        converge_result = await execute_cm_run(converge_run_id)
        if str((converge_result or {}).get("status") or "") == STATUS_SUCCEEDED:
            steps[1]["status"] = "succeeded"
            await _write_audit(
                adapter,
                user_id=actor,
                action=ACTION_CHAIN_STEP_COMPLETED,
                resource_type=RESOURCE_TYPE_CHAIN,
                resource_id=cid,
                details={
                    "proposal_id": pid,
                    "project_id": project_id,
                    "step": "cm_converge",
                    "run_id": converge_run_id,
                },
            )
        else:
            steps[1]["status"] = "failed"
            await _write_audit(
                adapter,
                user_id=actor,
                action=ACTION_CHAIN_STEP_FAILED,
                resource_type=RESOURCE_TYPE_CHAIN,
                resource_id=cid,
                details={
                    "proposal_id": pid,
                    "project_id": project_id,
                    "step": "cm_converge",
                    "run_id": converge_run_id,
                    "error": str((converge_result or {}).get("error") or "")[:2000],
                },
            )
            return await halt(
                failed_step="cm_converge",
                reason="cm_converge_failed",
                error=str(
                    (converge_result or {}).get("error")
                    or f"converge status={(converge_result or {}).get('status') or 'unknown'}"
                ),
            )

        # -- 3) cm_verify: same entry point; drift normalization rides along ---
        verify_run_id = await _insert_chain_run(
            adapter,
            project_id=project_id,
            binding_id=str(binding.get("id") or ""),
            kind="verify",
            source_event_id=primary_event,
        )
        steps[2]["run_id"] = verify_run_id
        verify_result = await execute_cm_run(verify_run_id)
        if str((verify_result or {}).get("status") or "") == STATUS_SUCCEEDED:
            steps[2]["status"] = "succeeded"
            await _write_audit(
                adapter,
                user_id=actor,
                action=ACTION_CHAIN_COMPLETED,
                resource_type=RESOURCE_TYPE_CHAIN,
                resource_id=cid,
                details={
                    "proposal_id": pid,
                    "project_id": project_id,
                    "run_id": verify_run_id,
                },
            )
            summary["status"] = "completed"
            return summary

        steps[2]["status"] = "failed"
        await _write_audit(
            adapter,
            user_id=actor,
            action=ACTION_CHAIN_STEP_FAILED,
            resource_type=RESOURCE_TYPE_CHAIN,
            resource_id=cid,
            details={
                "proposal_id": pid,
                "project_id": project_id,
                "step": "cm_verify",
                "run_id": verify_run_id,
                "error": str((verify_result or {}).get("error") or "")[:2000],
            },
        )
        return await halt(
            failed_step="cm_verify",
            reason="cm_verify_failed",
            error=str(
                (verify_result or {}).get("error")
                or f"verify status={(verify_result or {}).get('status') or 'unknown'}"
            ),
        )
    except Exception as exc:  # noqa: BLE001 - containment doctrine, verbatim
        logger.exception("chain_executor: chain %s crashed for proposal %s", cid, pid)
        summary["status"] = "halted"
        summary["error"] = str(exc)
        return summary
