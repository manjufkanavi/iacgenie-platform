# SPDX-License-Identifier: MPL-2.0
"""Composite CM dry-run preview (card P2.1 \u2014 combined human-review gate).

The preview is the CONFIG half of a composite session's single approval: a
LOOK-ONLY sandbox run (``--check --diff`` / InsSpec preflight / ``bolt plan show
--noop``) against throwaway container targets, proving what CONFIGURE *would*
do before a human signs the combined review. It mirrors
``routers/cm.py::sandbox_deploy``'s chain (policy -> guard -> workspace ->
spawn -> exec -> teardown) but is strictly non-mutating and NEVER fabricates a
result: every fault collapses to an honest status object
(``no_playbook`` / ``sim_disabled`` / ``error``), because the approve endpoint
refuses to stamp an unreviewed config half.

Caching rides the existing metadata column (``generation_jobs.metadata
["config_preview"]``, lost-update-safe via ``merge_generation_job_metadata``)
plus an in-process mirror \u2014 deliberately NOT ``artifact_persister`` /
``tofu_artifacts`` (their type whitelist / CHECK+FK would need a migration,
which this card forbids).

Everything here is defensive: no public function raises.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: Cap on the output tail carried into the review document (bytes).
OUTPUT_TAIL_CAP = 8 * 1024

#: In-process mirror of the metadata stamp (fast path for repeated GETs).
_preview_cache: Dict[str, Dict[str, Any]] = {}


def session_workspace_dir(session_id: str) -> str:
    """Sandbox workspace path for ``session_id`` (side-effect free).

    Mirrors ``modules.workflow_engine.orchestrator._session_workspace_dir``
    (env read at call time) WITHOUT its ``makedirs`` side effect — the gate
    path must never create directories. Missing directories simply digest to
    "no files yet".
    """
    import os

    root = os.environ.get("WORKSPACE_ROOT", "/workspace/sandboxes")
    return str(Path(str(root)) / str(session_id or ""))


def clear_preview_cache() -> None:
    """Drop the in-process previews (test isolation hook)."""
    _preview_cache.clear()


# ---------------------------------------------------------------------------
# Inputs digest (pure filesystem read)
# ---------------------------------------------------------------------------


def _primary_cm_component(spec: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Return ``(component, namespace)`` for the PRIMARY (first) CM component.

    The namespace map is recomputed over the FULL normalized-component order
    with a fresh ``seen`` dict \u2014 the identical deterministic-by-position
    algorithm the coder run and the orchestrator validating node use, so the
    namespace matches byte-for-byte.
    """
    try:
        from services.coder_prompt_packs import component_namespace
        from services.spec_components import CM_TOOLS, _parse_spec, normalize_spec

        # Persisted refined_spec may be a JSON string; normalize_spec passes
        # non-dicts through, so parse tolerantly first.
        normalized = normalize_spec(_parse_spec(spec))
        components = normalized.get("components") if isinstance(normalized, dict) else None
        if not isinstance(components, list):
            return None, None
        seen: Dict[str, int] = {}
        for comp in components:
            if not isinstance(comp, dict):
                continue
            namespace = component_namespace(comp, seen)
            if comp.get("tool") in CM_TOOLS:
                return comp, namespace
        return None, None
    except Exception as exc:  # noqa: BLE001 - tolerant like every sibling
        logger.warning("config_preview: primary CM component lookup failed: %s", exc)
        return None, None


def _tool_suffixes(tool: str) -> Tuple[List[str], bool]:
    """(source suffixes, discover-playbooks-flag) for one CM tool."""
    if tool == "ansible":
        return ([], True)
    if tool == "chef":
        return ([".rb"], False)
    if tool == "puppet":
        return ([".pp"], False)
    return ([], False)


def _discovered_files(ws_dir: Any, tool: str, namespace: Optional[str]) -> List[Tuple[str, Path]]:
    """Discovered (workspace-relative path, absolute path) pairs, sorted."""
    if not namespace:
        return []
    try:
        from services.component_validator import (
            _discover_playbooks,  # noqa: PLC0415 - shared discovery contract
            _discover_source_files,
        )

        workspace = Path(str(ws_dir))
        ns_dir = workspace / namespace
        found: List[str] = []
        suffixes, want_playbooks = _tool_suffixes(tool)
        if want_playbooks:
            found.extend(_discover_playbooks(workspace, ns_dir))
        for suffix in suffixes:
            found.extend(_discover_source_files(workspace, ns_dir, suffix))
        pairs: List[Tuple[str, Path]] = []
        for rel in sorted(set(found)):
            abs_p = workspace / rel
            if abs_p.is_file():
                pairs.append((rel, abs_p))
        return pairs
    except Exception as exc:  # noqa: BLE001 - a broken tree degrades to "nothing"
        logger.warning("config_preview: file discovery failed under %s: %s", ws_dir, exc)
        return []


def inputs_digest(ws_dir: Any, spec: Any) -> str:
    """sha256 over (derived tool, ordered ``[(relpath, file_sha256)]``).

    Cheap enough to run on EVERY gate check: it reads only the generated CM
    component files, never the infra tree. Empty input sets still produce a
    stable digest (the tool alone), so "no files yet" compares equal over time.
    """
    try:
        from services.spec_components import resolve_cm_tool

        tool = resolve_cm_tool(spec)
        _comp, namespace = _primary_cm_component(spec)
        entries: List[List[str]] = []
        for rel, abs_p in _discovered_files(ws_dir, tool, namespace):
            digest = hashlib.sha256(abs_p.read_bytes()).hexdigest()
            entries.append([rel, digest])
        payload = json.dumps({"tool": tool, "files": entries}, sort_keys=True,
                             separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
    except Exception as exc:  # noqa: BLE001 - digest faults must not crash callers
        logger.warning("config_preview: inputs_digest failed: %s", exc)
        return ""


# ---------------------------------------------------------------------------
# Cached preview (metadata stamp + in-process mirror)
# ---------------------------------------------------------------------------


async def cached_preview(session_id: str, job: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The last persisted preview document for ``session_id`` (or ``None``).

    ``job`` may carry an ALREADY-READ generation job (the callers on the hot
    gate path avoid a second database round-trip); otherwise the job is read
    lazily. In-process mirror wins when present. Never raises.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return None
    cached = _preview_cache.get(sid)
    if cached is not None:
        return dict(cached)
    try:
        if job is None:
            from db.db_provider import db_provider  # noqa: PLC0415 - lazy by design

            job = await db_provider.get_generation_job(sid)
        if not isinstance(job, dict):
            return None
        metadata = job.get("metadata")
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except (ValueError, TypeError):
                metadata = None
        if not isinstance(metadata, dict):
            try:
                from db.adapters.postgres_adapter import coerce_metadata_dict

                metadata = coerce_metadata_dict(job.get("metadata")) or {}
            except Exception:  # noqa: BLE001 - offline contexts
                metadata = {}
        doc = metadata.get("config_preview")
        if isinstance(doc, dict) and doc:
            _preview_cache[sid] = dict(doc)
            return dict(doc)
        return None
    except Exception as exc:  # noqa: BLE001 - unreadable stamp reads as "absent"
        logger.warning("config_preview: cached lookup failed for %s: %s", sid, exc)
        return None


def composite_stamp_validity(
    stamp: Optional[Dict[str, Any]],
    preview: Optional[Dict[str, Any]],
    plan_sha: Optional[str],
    current_digest: Optional[str],
) -> Tuple[bool, str]:
    """THE single validity predicate for metadata.composite_approval stamps.

    Returns (ok, reason_code); reason_code is "" when valid, else one of:
      no_stamp | plan_sha_mismatch | preview_missing | preview_sha_mismatch
      | inputs_changed | preview_stale
    Check order mirrors the apply-gate probe's citable-reason precedence.
    Never raises. An honest-status doc IS valid review content: it carries no
    inputs_digest, so the state-binding clause applies to success docs only.
    """
    try:
        if not isinstance(stamp, dict) or not stamp:
            return (False, "no_stamp")
        if not plan_sha or str(stamp.get("plan_sha256") or "") != str(plan_sha):
            return (False, "plan_sha_mismatch")
        if not isinstance(preview, dict) or not preview:
            return (False, "preview_missing")
        if str(preview.get("sha256") or "") != str(
            stamp.get("config_preview_sha256") or ""
        ):
            return (False, "preview_sha_mismatch")
        if not current_digest or str(stamp.get("config_preview_inputs_digest") or "") != str(
            current_digest
        ):
            # Empty current digest fails closed (matches the probe's precedent).
            return (False, "inputs_changed")
        if not preview.get("status") and str(preview.get("inputs_digest") or "") != str(
            current_digest
        ):
            # Success-doc state binding only; honest docs carry no inputs_digest.
            return (False, "preview_stale")
        return (True, "")
    except Exception as exc:  # noqa: BLE001 - the predicate must never raise
        logger.warning("config_preview: validity check failed: %s", exc)
        return (False, "no_stamp")


async def _persist_stamp(session_id: str, doc: Dict[str, Any]) -> None:
    """Best-effort metadata stamp; failures are logged, never raised."""
    sid = str(session_id or "").strip()
    if not sid:
        return
    try:
        from db.db_provider import db_provider  # noqa: PLC0415

        await db_provider.merge_generation_job_metadata(sid, {"config_preview": doc})
    except Exception as exc:  # noqa: BLE001 - the in-process cache still serves
        logger.warning("config_preview: stamp persistence failed for %s: %s", sid, exc)


async def _finalize(sid: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    """Cache + persist ANY terminal doc (success OR honest status).

    Honest docs are deterministic for a given state (stable sha256 -> idempotent
    re-stamps); persisting them lets the apply gate find what the human signed.
    """
    if sid:
        _preview_cache[sid] = dict(doc)
        await _persist_stamp(sid, doc)
    return doc


def _stage_ok(tool: str, result: Dict[str, Any]) -> bool:
    """Per-tool exit semantics (mirror of routers/cm.py::_sandbox_stage_ok).

    puppet with ``--detailed-exitcodes``: 0 (no changes) AND 2 (changes) are
    success; everything else non-zero fails. A timeout is never ok.
    """
    if result.get("timed_out"):
        return False
    code = result.get("exit_code")
    if str(tool or "").strip().lower() == "puppet":
        return code in (0, 2)
    return code == 0


def _doc_sha256(doc: Dict[str, Any]) -> str:
    """Canonical sha256 of the document EXCLUDING the sha field itself."""
    body = {k: v for k, v in doc.items() if k != "sha256"}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


#: Chef honesty note carried on the success doc (card F4). Chef has no native
#: noop, so the sandbox verify re-runs the converge command as an idempotency
#: proof — deliberately NOT phrased as a dry-run/simulated apply (the argv in
#: the same doc is ``chef-apply recipe.rb``, so anything softer would lie).
CHEF_PREVIEW_NOTE = (
    "Chef has no native noop: this preview re-runs the converge command inside "
    "a sandbox node container as an idempotency proof — it is not a simulated "
    "apply and says nothing about remote state."
)


def _success_note(tool: Any) -> Optional[str]:
    """Tool-specific honesty note for the success doc (chef only; else ``None``)."""
    if str(tool or "").strip().lower() == "chef":
        return CHEF_PREVIEW_NOTE
    return None


def _honest_status(status: str, detail: str = "", **extra: Any) -> Dict[str, Any]:
    doc: Dict[str, Any] = {"status": status, "detail": detail, **extra}
    doc["sha256"] = _doc_sha256(doc)
    return doc


# ---------------------------------------------------------------------------
# Generation (sandbox look-only chain \u2014 synchronous docker in-request, the
# established /dry-run//preview precedent; the CACHED path is instant)
# ---------------------------------------------------------------------------


async def generate_preview(
    session_id: str, ws_dir: Any, spec: Any, project_id: Optional[str]
) -> Dict[str, Any]:
    """Run the CM dry-run preview chain; return the review document. NEVER raises.

    Chain (mirrors ``routers/cm.py::sandbox_deploy``, LOOK-ONLY throughout):
    derive tool -> discover generated playbooks -> resolve policy (spec-derived
    tool overrides the election field, the sanctioned dataclass pattern) ->
    ``apply_guard('preview')`` -> render workspace -> spawn node -> exec the
    tool's verify vector -> teardown. Every fault returns an honest status
    object; the review card must always render.
    """
    sid = str(session_id or "").strip()
    try:
        from services.spec_components import _parse_spec, has_cm_component, resolve_cm_tool

        if not sid:
            return await _finalize(sid, _honest_status("error", "session_id is required"))
        tool = resolve_cm_tool(spec)
        # has_cm_component is dict-only; persisted refined_spec may be a JSON
        # string, so normalise through the tolerant parser first.
        cm_components = has_cm_component(_parse_spec(spec))
        if tool == "none" or not cm_components:
            return await _finalize(
                sid,
                _honest_status(
                    "no_playbook",
                    "spec carries no configuration-management component",
                    tool=tool,
                ),
            )
        _comp, namespace = _primary_cm_component(spec)
        files = _discovered_files(ws_dir, tool, namespace)
        if not files:
            return await _finalize(
                sid,
                _honest_status(
                    "no_playbook",
                    f"no generated {tool} playbook found under '{namespace}'",
                    tool=tool,
                    namespace=namespace,
                ),
            )

        from services import cm_runner
        from services import cm_sim_profiles

        policy = await cm_sim_profiles.resolve_policy(str(project_id or ""))
        # Sanctioned dataclass-field override (precedent: routers/cm.py
        # sandbox_deploy overrides policy.image): the SPEC-derived tool wins.
        policy.cm_tool = tool
        policy.image = cm_runner.resolve_sandbox_node_image(tool)
        if not policy.enabled:
            return await _finalize(
                sid,
                _honest_status(
                    "sim_disabled",
                    f"cm sandbox disabled for project '{policy.project_id}' "
                    "(set projects.cm_sim_enabled=true)",
                    tool=tool,
                ),
            )
        try:
            cm_sim_profiles.apply_guard(sid, policy, "preview")
        except cm_sim_profiles.SimPolicyRefused as exc:
            return await _finalize(
                sid, _honest_status("sim_disabled", str(exc), tool=tool)
            )

        playbooks: Dict[str, Dict[str, str]] = {tool: {}}
        for rel, abs_p in files:
            try:
                playbooks[tool][Path(rel).name] = abs_p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return await _finalize(
                    sid,
                    _honest_status(
                        "error", f"cannot read generated playbook {rel}: {exc}", tool=tool
                    ),
                )

        digest = inputs_digest(ws_dir, spec)
        workspace = cm_runner.render_sandbox_workspace(
            sid, policy, project_id=str(project_id or ""), playbooks=playbooks
        )
        try:
            containers = cm_runner.spawn_node_containers(sid, policy, workspace=workspace)
            argv = cm_runner.sandbox_argv(tool, "verify")
            result = await asyncio.to_thread(
                cm_runner.sandbox_exec,
                containers[0],
                argv,
                cm_runner.timeout_for_kind("verify"),
                "root",
            )
        finally:
            try:
                await cm_sim_profiles.teardown_targets(sid)
            except Exception as exc:  # noqa: BLE001 - teardown is best effort
                logger.warning("config_preview: teardown failed for %s: %s", sid, exc)

        doc: Dict[str, Any] = {
            "session_id": sid,
            "tool": tool,
            "mode": "verify",
            "argv": argv,
            "exit_code": result.get("exit_code"),
            "timed_out": bool(result.get("timed_out")),
            "ok": _stage_ok(tool, result),
            "output_tail": str(result.get("output_tail") or "")[-OUTPUT_TAIL_CAP:],
            "targets": list(containers),
            "profile": policy.profile,
            "node_topology": "container-native",
            "fidelity": "SIMULATED",
            "inputs_digest": digest,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        note = _success_note(tool)
        if note is not None:
            doc["note"] = note
        doc["sha256"] = _doc_sha256(doc)
        return await _finalize(sid, doc)
    except Exception as exc:  # noqa: BLE001 - the review card must always render
        logger.warning("config_preview: generation failed for %s: %s", sid, exc)
        return await _finalize(sid, _honest_status("error", f"{type(exc).__name__}: {exc}"))


__all__ = [
    "OUTPUT_TAIL_CAP",
    "clear_preview_cache",
    "cached_preview",
    "composite_stamp_validity",
    "generate_preview",
    "inputs_digest",
    "session_workspace_dir",
]
