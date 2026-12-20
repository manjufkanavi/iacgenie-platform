# SPDX-License-Identifier: MPL-2.0
"""OpenTofu plan JSON pipeline (VFY-2.2): parse ``tofu show -json``, derive a reviewable
resource summary, persist plan artifacts to MinIO + ``tofu_artifacts`` rows, cache the latest
parsed plan per session, and emit ``plan_ready``.

Design notes:

  * :func:`parse_show_json` and :func:`plan_sha256` are pure functions: no IO, no globals.
    The digest is SEMANTIC (the volatile ``timestamp`` key is stripped before hashing) so an
    approval survives no-op re-plans while any resource change invalidates it.
  * Everything that touches MinIO, the database or Redis is BEST EFFORT: a persistence
    hiccup degrades to a degraded descriptor (or ``{}``) and never propagates, because the
    plan stage itself already succeeded.
  * The in-memory :data:`_latest_plans` cache is the single source of truth shared by
    ``routers/tofu.py`` and the orchestrator planning node; :func:`latest_plan_sha_from_db`
    covers the cold-cache case (container restart) via ``tofu_runs`` / ``tofu_artifacts``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Attribute names whose VALUE must never leave the process in cleartext.
SENSITIVE_ATTR_RE = re.compile(
    r"(pass(word|wd)?|secret|token|credential|private_key|api[_-]?key|access[_-]?key)",
    re.IGNORECASE,
)

#: Placeholder substituted for sensitive values in reviewer-facing output.
MASK = "***masked***"

#: Rendered scalar ceiling; longer strings are cut and suffixed.
MAX_STRING_VALUE_CHARS = 200
MAX_TRUNCATE_SUFFIX = "...[truncated]"

#: Nesting ceiling: deeper subtrees collapse into a single opaque leaf.
MAX_DEPTH = 6

#: Report ceilings so a huge plan can never produce a huge response/object.
MAX_RESOURCES_REPORTED = 100
MAX_ATTRS_PER_RESOURCE = 60


# ---------------------------------------------------------------------------
# Rendering / flattening helpers
# ---------------------------------------------------------------------------


def _render_scalar(value: Any) -> Optional[str]:
    """Render one leaf value as a short, comparable string (``None`` stays ``None``)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, default=str)
        except (TypeError, ValueError):
            text = repr(value)
    if len(text) > MAX_STRING_VALUE_CHARS:
        return text[:MAX_STRING_VALUE_CHARS] + MAX_TRUNCATE_SUFFIX
    return text


def _mask_path(path: str) -> bool:
    """True when ANY dotted segment of ``path`` looks like a secret carrier."""
    for segment in str(path or "").split("."):
        if segment and SENSITIVE_ATTR_RE.search(segment):
            return True
    return False


def _flatten(obj: Any, prefix: str = "", depth: int = 0) -> "OrderedDict[str, Any]":
    """Flatten nested dicts into dotted paths; non-dict values become leaves.

    Subtrees at ``depth >= MAX_DEPTH`` are emitted verbatim as ONE leaf at the current
    path so deeply nested provider objects cannot explode the report. A non-dict at the
    top level (with no prefix) yields an empty mapping.
    """
    flat: "OrderedDict[str, Any]" = OrderedDict()
    if not isinstance(obj, dict):
        if prefix:
            flat[prefix] = obj
        return flat
    if depth >= MAX_DEPTH:
        if prefix:
            flat[prefix] = obj
        return flat
    for key, value in obj.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            flat.update(_flatten(value, path, depth + 1))
        else:
            flat[path] = value
    return flat


def _cap(items: "list[str]") -> "list[str]":
    """Bound a path list (deterministic order preserved by the caller)."""
    return list(items)[:MAX_ATTRS_PER_RESOURCE]


def _diff_attributes(before: Any, after: Any) -> Dict[str, Any]:
    """Compare the flattened ``before``/``after`` attribute trees of one resource.

    Comparison uses RENDERED scalars so booleans/numbers/lists diff consistently;
    sensitive paths are masked for DISPLAY only (their difference is still reported,
    never their value). Lists are capped at :data:`MAX_ATTRS_PER_RESOURCE`.
    """
    left = _flatten(before) if isinstance(before, dict) else OrderedDict()
    right = _flatten(after) if isinstance(after, dict) else OrderedDict()

    before_paths = set(left)
    after_paths = set(right)
    added = _cap(sorted(after_paths - before_paths))
    removed = _cap(sorted(before_paths - after_paths))

    updated: "list[Dict[str, Any]]" = []
    unchanged = 0
    for path in sorted(before_paths & after_paths):
        before_value = _render_scalar(left[path])
        after_value = _render_scalar(right[path])
        if before_value == after_value:
            unchanged += 1
            continue
        shown_before = MASK if _mask_path(path) else before_value
        shown_after = MASK if _mask_path(path) else after_value
        updated.append(
            {"attribute": path, "before": shown_before, "after": shown_after}
        )
    return {
        "added": added,
        "removed": removed,
        "updated": updated[:MAX_ATTRS_PER_RESOURCE],
        "unchanged": unchanged,
    }


# ---------------------------------------------------------------------------
# Parsing / digests
# ---------------------------------------------------------------------------


def parse_show_json(show: Any) -> Dict[str, Any]:
    """Derive the reviewable summary of a decoded ``tofu show -json`` document.

    Raises ``ValueError`` when ``show`` is not a JSON object (callers treat that as
    "nothing reviewable" and skip persistence).
    """
    if not isinstance(show, dict):
        raise ValueError("plan JSON is not an object")

    changes = show.get("resource_changes")
    if not isinstance(changes, list):
        changes = []

    entries: "list[Dict[str, Any]]" = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        meta = change.get("change")
        meta = meta if isinstance(meta, dict) else {}

        actions_raw = meta.get("actions") or []
        if not isinstance(actions_raw, list):
            actions_raw = []
        actions = [a for a in actions_raw if isinstance(a, str)]

        # OpenTofu speaks BOTH vocabularies: legacy Terraform "add" and the
        # newer "create" (modern OpenTofu emits "create" for brand-new
        # resources). Either spelling counts as an addition.
        if {"add", "create"} & set(actions):
            category = "add"
        elif "update" in actions:
            category = "change"
        elif "delete" in actions:
            category = "destroy"
        elif actions == ["no-op"]:
            category = "noop"
        elif actions == ["read"]:
            category = "read"
        else:
            category = "other"

        entries.append(
            {
                "address": str(change.get("address") or ""),
                "type": change.get("type"),
                "name": change.get("name"),
                "provider_name": change.get("provider_name"),
                "mode": change.get("mode") or "managed",
                "actions": actions,
                "category": category,
                "attributes": _diff_attributes(meta.get("before"), meta.get("after")),
            }
        )

    # Membership semantics, mirroring TofuRunner._plan_artifacts counting
    # (both the legacy "add" and the modern OpenTofu "create" spellings).
    planned_add = sum(1 for e in entries if {"add", "create"} & set(e["actions"]))
    planned_change = sum(1 for e in entries if "update" in e["actions"])
    planned_destroy = sum(1 for e in entries if "delete" in e["actions"])
    no_op = sum(1 for e in entries if e["category"] == "noop")
    read = sum(1 for e in entries if e["category"] == "read")

    output_changes = show.get("output_changes")
    return {
        "format_version": show.get("format_version"),
        "terraform_version": show.get("terraform_version"),
        "timestamp": show.get("timestamp"),
        "planned_add": planned_add,
        "planned_change": planned_change,
        "planned_destroy": planned_destroy,
        "resource_summary": {
            "add": planned_add,
            "change": planned_change,
            "destroy": planned_destroy,
            "no_op": no_op,
            "read": read,
            "total": len(entries),
        },
        "resources": entries[:MAX_RESOURCES_REPORTED],
        "resources_truncated": len(entries) > MAX_RESOURCES_REPORTED,
        "output_changes": len(output_changes) if isinstance(output_changes, list) else 0,
    }


def _canonical_json(value: Any) -> str:
    """Deterministic json dump used ONLY for ordering comparisons below."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _canonical_relevant_attributes(attributes: Any) -> Any:
    """Order-insensitive canonicalization of ``relevant_attributes`` for hashing.

    OpenTofu/providers build this list from Go maps, whose iteration order is
    randomized on every plan run: two no-op re-plans of IDENTICAL code can emit
    the same entries in a different order (live: ``[id,arn,bucket]`` vs
    ``[bucket,id,arn]``), which leaked through ``sort_keys`` (dict keys only) and
    broke the approval-stays-valid contract. Sort each entry's inner
    ``attribute`` list, then the outer list by canonical json. NO other list is
    reordered anywhere: terraform list order IS semantic (``resource_changes``,
    ``change.after``, ...). Non-list input passes through untouched.
    """
    if not isinstance(attributes, list):
        return attributes
    canonicalized = []
    for entry in attributes:
        if isinstance(entry, dict) and isinstance(entry.get("attribute"), list):
            entry = dict(entry)
            entry["attribute"] = sorted(entry["attribute"], key=_canonical_json)
        canonicalized.append(entry)
    return sorted(canonicalized, key=_canonical_json)


def plan_sha256(show: Dict[str, Any]) -> str:
    """Semantic SHA-256 of a plan document (volatile ``timestamp`` excluded).

    Identical configurations re-planned at different moments hash identically, so a
    recorded approval stays valid across no-op re-plans; any difference inside
    ``resource_changes`` produces a different digest (stale-approval detection).
    ``relevant_attributes`` is order-canonicalized first (Go-map iteration
    order is randomized per run -- see :func:`_canonical_relevant_attributes`).
    """
    semantic = {k: v for k, v in (show or {}).items() if k != "timestamp"}
    if "relevant_attributes" in semantic:
        semantic["relevant_attributes"] = _canonical_relevant_attributes(
            semantic["relevant_attributes"]
        )
    blob = json.dumps(
        semantic, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ---------------------------------------------------------------------------
# Latest-plan cache (shared by the router and the orchestrator)
# ---------------------------------------------------------------------------

#: Cached plan descriptors keyed by session id (single source of truth for the gate).
_latest_plans: "Dict[str, Dict[str, Any]]" = {}


def cache_plan(session_id: str, entry: Dict[str, Any]) -> None:
    """Store (copy of) a plan descriptor for ``session_id``."""
    _latest_plans[session_id] = dict(entry)


def get_cached_plan(session_id: str) -> "Optional[Dict[str, Any]]":
    """Return the cached descriptor for ``session_id`` (or ``None``)."""
    return _latest_plans.get(session_id)


def clear_plan_cache() -> None:
    """Drop every cached descriptor (used by tests and shutdown hooks)."""
    _latest_plans.clear()


async def latest_plan_sha_from_db(session_id: str) -> "Optional[str]":
    """Cold-cache fallback: sha256 of the newest successful plan run's ``plan`` artifact.

    Returns ``None`` when nothing is recorded or the lookup blows up (logged).
    """

    def _lookup() -> "Optional[str]":
        # Lazy import: keeps this module import-light and lets tests swap the accessor.
        from repositories.tofu_repository import get_tofu_repository

        repo = get_tofu_repository()
        run = repo.latest_run(session_id, "plan", status="success")
        if not isinstance(run, dict):
            return None
        run_id = run.get("id")
        if not run_id:
            return None
        for artifact in list(repo.list_artifacts(str(run_id)) or []):
            if isinstance(artifact, dict) and artifact.get("kind") == "plan":
                return artifact.get("sha256")
        return None

    try:
        return await asyncio.to_thread(_lookup)
    except Exception as exc:  # noqa: BLE001 - degradation is the intended behaviour
        logger.warning("plan sha lookup failed for session %s (non-fatal): %s", session_id, exc)
        return None


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _stamp() -> str:
    """UTC timestamp + random suffix: collision-free, lexically sortable filenames."""
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:6]


async def persist_plan(
    session_id: str,
    show_json: Dict[str, Any],
    tfplan_path: "Optional[Path]",
    run_id: "Optional[str]",
    iteration: int = 1,
    broadcaster: "Any" = None,
) -> Dict[str, Any]:
    """Persist one plan document everywhere it belongs; NEVER raises.

    Steps (each independently guarded, so partial success still yields a descriptor):
    parse -> upload JSON plan to MinIO -> upload binary tfplan -> register
    ``tofu_artifacts`` rows -> refresh the session cache -> broadcast ``plan_ready``.
    """
    try:
        try:
            parsed = parse_show_json(show_json)
        except ValueError as exc:
            logger.warning(
                "plan pipeline skipped for session %s: %s", session_id, exc
            )
            return {}
        sha = plan_sha256(show_json)
        raw = json.dumps(show_json, indent=2, sort_keys=True).encode("utf-8")

        plan_key: "Optional[str]" = None
        tfplan_key: "Optional[str]" = None
        tfplan_sha: "Optional[str]" = None
        tfplan_size: "Optional[int]" = None

        persister: "Any" = None
        try:
            from modules.artifact_store.artifact_persister import artifact_persister

            persister = artifact_persister
        except Exception as exc:  # noqa: BLE001 - storage stack may be unconfigured
            logger.warning("artifact persister unavailable (non-fatal): %s", exc)

        # ---- 2) the decoded plan document ------------------------------------
        if persister is not None:
            try:
                res = await persister.upload_artifact(
                    session_id=session_id,
                    iteration_num=max(1, int(iteration)),
                    artifact_type="plan",
                    filename=f"plan-{_stamp()}.json",
                    content=raw,
                    content_type="application/json",
                    metadata={
                        "description": "tofu show -json plan (VFY-2.2)",
                        "format": "tofu-plan-json",
                    },
                )
                plan_key = (res or {}).get("storage_path")
            except Exception as exc:  # noqa: BLE001 - best effort by definition
                logger.warning(
                    "plan artifact upload failed for session %s (non-fatal): %s",
                    session_id,
                    exc,
                )

        # ---- 3) the binary tfplan (review artefact, opaque blob) -------------
        try:
            if persister is not None and tfplan_path is not None:
                candidate = Path(tfplan_path)
                if candidate.is_file():
                    data = candidate.read_bytes()
                    from config.storage_config import storage_config

                    if len(data) <= storage_config.ARTIFACT_MAX_SIZE:
                        res2 = await persister.upload_artifact(
                            session_id=session_id,
                            iteration_num=max(1, int(iteration)),
                            artifact_type="output",
                            filename=f"tfplan-{_stamp()}.bin",
                            content=data,
                            content_type="application/octet-stream",
                            metadata={"description": "binary tfplan (VFY-2.2)"},
                        )
                        tfplan_key = (res2 or {}).get("storage_path")
                        tfplan_sha = hashlib.sha256(data).hexdigest()
                        tfplan_size = len(data)
                    else:
                        logger.warning(
                            "tfplan too large to archive for session %s (%s bytes)",
                            session_id,
                            len(data),
                        )
        except Exception as exc:  # noqa: BLE001 - best effort by definition
            logger.warning(
                "tfplan artifact upload failed for session %s (non-fatal): %s",
                session_id,
                exc,
            )
            tfplan_key = None
            tfplan_sha = None
            tfplan_size = None

        # ---- 4) tofu_artifacts rows binding the objects to the run -----------
        if run_id and (plan_key or tfplan_key):
            try:
                from repositories.tofu_repository import get_tofu_repository

                repo = get_tofu_repository()
                if plan_key:

                    def _register_plan() -> None:
                        # NB: the registered digest is the SEMANTIC plan sha
                        # (volatile timestamp stripped) that approvals bind to —
                        # not the byte hash of the uploaded pretty-printed object.
                        repo.add_artifact(
                            run_id, "plan", plan_key, size=len(raw), sha256=sha
                        )

                    await asyncio.to_thread(_register_plan)
                if tfplan_key and tfplan_size is not None:

                    def _register_tfplan() -> None:
                        repo.add_artifact(
                            run_id,
                            "tfplan",
                            tfplan_key,
                            size=tfplan_size,
                            sha256=tfplan_sha,
                        )

                    await asyncio.to_thread(_register_tfplan)
            except Exception as exc:  # noqa: BLE001 - bookkeeping is optional
                logger.warning(
                    "plan artifact rows registration failed for session %s (non-fatal): %s",
                    session_id,
                    exc,
                )

        # ---- 5) session cache (drives the apply gate) ------------------------
        try:
            cache_plan(
                session_id,
                {
                    "parsed": parsed,
                    "sha256": sha,
                    "run_id": run_id,
                    "plan_minio_key": plan_key,
                    "tfplan_minio_key": tfplan_key,
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
            )
        except Exception as exc:  # noqa: BLE001 - cache is a convenience
            logger.warning("plan cache write failed for session %s: %s", session_id, exc)

        # ---- 6) plan_ready broadcast ----------------------------------------
        if broadcaster is not None and hasattr(broadcaster, "broadcast_plan_ready"):
            try:
                broadcaster.broadcast_plan_ready(
                    session_id,
                    parsed["resource_summary"],
                    plan_sha256=sha,
                    planned_add=parsed["planned_add"],
                    planned_change=parsed["planned_change"],
                    planned_destroy=parsed["planned_destroy"],
                )
            except Exception as exc:  # noqa: BLE001 - broadcast never breaks persistence
                logger.warning(
                    "plan_ready broadcast failed for session %s (non-fatal): %s",
                    session_id,
                    exc,
                )

        # ---- 7) descriptor ---------------------------------------------------
        return {
            "plan_sha256": sha,
            "resource_summary": parsed["resource_summary"],
            "planned_add": parsed["planned_add"],
            "planned_change": parsed["planned_change"],
            "planned_destroy": parsed["planned_destroy"],
            "plan_minio_key": plan_key,
            "tfplan_minio_key": tfplan_key,
            "run_id": run_id,
        }
    except Exception as exc:  # noqa: BLE001 - persistence must never break a stage
        logger.warning(
            "plan pipeline failed for session %s (non-fatal): %s", session_id, exc
        )
        return {}


async def persist_plan_for_session(
    session_id: str,
    runner: "Any",
    broadcaster: "Any" = None,
    attempt: int = 1,
) -> Dict[str, Any]:
    """Autonomous-mode wrapper used by the orchestrator planning node.

    Pulls the plan straight out of the runner (``show_plan_json``), opens a
    ``tofu_runs`` row for it and hands everything to :func:`persist_plan`.
    Returns ``{}`` on any gap; never raises.
    """
    try:
        show_fn = getattr(runner, "show_plan_json", None)
        if not callable(show_fn):
            logger.info(
                "plan pipeline skipped for session %s: runner cannot dump plan JSON",
                session_id,
            )
            return {}

        show = await show_fn(session_id)
        if not isinstance(show, dict):
            logger.info("plan pipeline skipped for session %s: no show JSON", session_id)
            return {}

        run_id: "Optional[str]" = None
        try:
            from repositories.tofu_repository import get_tofu_repository

            def _open_row() -> Dict[str, Any]:
                return get_tofu_repository().create_run(
                    session_id=session_id,
                    stage="plan",
                    attempt=attempt,
                    status="running",
                )

            run = await asyncio.to_thread(_open_row)
            run_id = (run or {}).get("id") or None
        except Exception as exc:  # noqa: BLE001 - the run row is bookkeeping
            logger.warning(
                "plan run row creation failed for session %s (non-fatal): %s",
                session_id,
                exc,
            )

        workspace_root = getattr(runner, "workspace_root", None)
        tfplan_path: "Optional[Path]" = (
            Path(workspace_root) / session_id / "tfplan" if workspace_root else None
        )

        descriptor = await persist_plan(
            session_id,
            show,
            tfplan_path,
            run_id,
            iteration=attempt,
            broadcaster=broadcaster,
        )

        if run_id:
            try:
                from repositories.tofu_repository import get_tofu_repository

                def _close_row() -> None:
                    get_tofu_repository().finish_run(
                        run_id,
                        status="success",
                        exit_code=0,
                        duration_ms=None,
                        stdout_ref=None,
                    )

                await asyncio.to_thread(_close_row)
            except Exception as exc:  # noqa: BLE001 - bookkeeping is optional
                logger.warning(
                    "plan run row close failed for session %s (non-fatal): %s",
                    session_id,
                    exc,
                )

        return descriptor
    except Exception as exc:  # noqa: BLE001 - autonomous mode degrades quietly
        logger.warning(
            "plan pipeline (session mode) failed for session %s (non-fatal): %s",
            session_id,
            exc,
        )
        return {}
