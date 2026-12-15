# SPDX-License-Identifier: MPL-2.0
"""ST-4: shared simulation-intent validation + persistence core.

One source of truth for mapping a deployment mode to simulation intent and for
writing that intent onto a generation_jobs row. Reused by:
  * ``POST /api/tofu/{session_id}/sim-policy`` (routers/tofu.py, VFY-3.4)
  * the workflow/generation start paths (routers/workflow.py, main.py /api/generate)

The database is touched lazily (``db.db_provider`` imported inside the coroutine)
so unit tests never need one — same discipline as services.sim_profiles.
Callers may also inject a provider explicitly (``provider=...``) so routers keep
patching the module-level name they already use in their own tests.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from services import sim_profiles

logger = logging.getLogger(__name__)

#: Deployment modes the platform understands (frontend contract: DeploymentMode).
DEPLOYMENT_MODES = ("aws", "localstack", "offline")

#: Valid sim_target values (identical to the SimPolicyRequest contract).
VALID_TARGETS = ("floci", "none")

#: Column read when resolving a project's deployment election (ST-3, migration 051).
_PROJECT_DEPLOYMENT_MODE_SQL = (
    "SELECT deployment_mode FROM projects WHERE id = %(project_id)s"
)


class SimPolicyValidationError(ValueError):
    """Operator intent is invalid; nothing was written. Carries an HTTP-ready detail."""

    def __init__(self, message: str, *, code: str, **extra) -> None:
        super().__init__(message)
        self.code = code
        self.detail: Dict[str, object] = {
            "error": "VALIDATION_ERROR",
            "message": message,
            "code": code,
            **extra,
        }


class SimPolicyRowMissing(LookupError):
    """No generation_jobs row exists for the given session id."""


class SimPolicyPersistError(RuntimeError):
    """The storage layer declined the write."""


def _rows_of(result: Any) -> List[Any]:
    """Normalise whatever ``execute_query`` returned into a list of driver rows."""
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


async def write_sim_policy(
    session_id: str,
    sim_target: str,
    sim_profile_id: Optional[str] = None,
    *,
    provider: Any = None,
) -> Dict[str, Optional[str]]:
    """Validate and persist simulation intent onto the generation-job row.

    Invariants (verbatim from the original VFY-3.4 set_sim_policy body):
      * ``sim_target`` must be exactly 'floci' or 'none';
      * ``sim_profile_id``, when supplied, must be a known PROFILES key;
      * ``'none'`` ALWAYS clears the profile — disabling simulation must never
        leave a stale profile behind.

    Raises SimPolicyValidationError / SimPolicyRowMissing / SimPolicyPersistError.
    Returns the persisted {"sim_target", "sim_profile_id"} pair.
    """
    if provider is None:
        # lazy: tests patch db.db_provider wholesale (or inject a provider)
        from db.db_provider import db_provider as provider

    target = sim_target
    if target not in VALID_TARGETS:
        raise SimPolicyValidationError(
            f"invalid sim_target '{target}'; valid targets: ['floci', 'none']",
            code="INVALID_SIM_TARGET",
        )
    profile_id = sim_profile_id
    if profile_id is not None and profile_id not in sim_profiles.PROFILES:
        raise SimPolicyValidationError(
            f"unknown sim_profile_id '{profile_id}'; valid profiles: "
            f"[{', '.join(sorted(sim_profiles.PROFILES))}]",
            code="UNKNOWN_SIM_PROFILE",
        )
    if target == "none":
        # Disabling simulation must leave no stale profile behind.
        profile_id = None

    job = await provider.adapter.get_generation_job(session_id)
    if not isinstance(job, dict):
        raise SimPolicyRowMissing(
            "no generation job row for this session — sim policy cannot be provisioned"
        )
    persisted = await provider.adapter.update_generation_job(
        session_id, {"sim_target": target, "sim_profile_id": profile_id}
    )
    if not persisted:
        logger.error(
            "storage layer declined the sim policy update for session %s", session_id
        )
        raise SimPolicyPersistError("could not persist sim policy")
    return {"sim_target": target, "sim_profile_id": profile_id}


def resolve_start_target(deployment_mode: Optional[str]) -> str:
    """Map a start request's deployment mode to its sim_target ('floci' | 'none').

    'localstack' guarantees simulated plan/apply; 'offline' and 'aws' (and an
    absent/empty mode) mean sim_target='none'. FAILS LOUDLY on an unknown mode,
    and on localstack when the simulation master switch is off — a start that
    cannot honour its guarantee must not claim success.

    ST-3 integration point: callers resolve the PROJECT's mode first (see
    :func:`resolve_project_deployment_mode`) and pass the winner here; this
    function stays mode-agnostic.
    """
    mode = str(deployment_mode or "aws").strip().lower()
    if mode not in DEPLOYMENT_MODES:
        raise SimPolicyValidationError(
            f"Unsupported deploymentMode '{deployment_mode}'. "
            f"Valid modes: {', '.join(DEPLOYMENT_MODES)}.",
            code="UNSUPPORTED_DEPLOYMENT_MODE",
            supported_modes=list(DEPLOYMENT_MODES),
        )
    if mode == "localstack" and not sim_profiles.sim_enabled():
        raise SimPolicyValidationError(
            "deploymentMode 'localstack' requires simulated plan/apply, but "
            f"{sim_profiles.SIM_ENABLED_ENV} is not enabled — the simulation "
            "guarantee cannot be honoured. Refusing to start rather than "
            "silently degrading to a real or fake apply.",
            code="SIMULATION_NOT_ENABLED",
            required_env=sim_profiles.SIM_ENABLED_ENV,
        )
    return "floci" if mode == "localstack" else "none"


async def resolve_project_deployment_mode(
    project_id: str, *, provider: Any = None
) -> Optional[str]:
    """Read a project's ``deployment_mode`` election (ST-3, migration 051).

    Mirrors ``routers.pipeline._resolve_project_cm_tool``: lazy duck-typed
    adapter access, tolerate-missing-column degradation, and every driver row
    shape normalised through ``cm_runner.row_to_dict``.

    Returns the stored mode lowercased, or ``None`` whenever the election
    cannot be determined: no adapter, an unreadable column (database predating
    migration 051), or no such project row. Every one of those degradations
    FALLS BACK to the request-supplied mode at the call site (priority order:
    project ▸ request ▸ 'aws') and is logged — a start must not die because a
    project lookup degraded. An UNKNOWN-but-readable mode is returned as-is and
    rejected loudly downstream by :func:`resolve_start_target`.
    """
    if provider is None:
        from db.db_provider import db_provider as provider  # lazy on purpose

    adapter = getattr(provider, "adapter", None)
    if adapter is None or not hasattr(adapter, "execute_query"):
        logger.warning(
            "no database adapter reachable - cannot read deployment_mode for "
            "project %s; falling back to the request-supplied mode",
            project_id,
        )
        return None

    try:
        result = adapter.execute_query(
            _PROJECT_DEPLOYMENT_MODE_SQL, {"project_id": project_id}
        )
        if hasattr(result, "__await__"):
            result = await result
    except Exception as exc:  # noqa: BLE001 - e.g. column missing pre-migration 051
        logger.warning(
            "could not read deployment_mode for project %s (%s) - falling back "
            "to the request-supplied mode",
            project_id,
            exc,
        )
        return None

    rows = _rows_of(result)
    if not rows:
        logger.warning(
            "project %s not found - falling back to the request-supplied mode",
            project_id,
        )
        return None

    from services import cm_runner  # lazy: shared row-shape mapper

    value = cm_runner.row_to_dict(rows[0], ("deployment_mode",)).get("deployment_mode")
    mode = str(value or "").strip().lower()
    return mode or None
