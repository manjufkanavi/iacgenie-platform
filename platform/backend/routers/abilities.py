# SPDX-License-Identifier: MPL-2.0
"""Abilities surface + the ``require_ability`` enforcement decorator (F8.4).

POLICY LIVES IN :mod:`services.permissions`; THIS MODULE IS THE HTTP GLUE:

* :func:`require_ability` - a FastAPI dependency factory modelled on
  ``require_admin`` (``middleware/auth_middleware.py``). Attach it to a route
  and a caller below the action's floor is refused with a structured 403
  BEFORE the handler runs.
* ``GET /api/abilities/me`` - the machine-readable answer the dashboard needs
  to HIDE what it may not do, instead of letting a viewer discover the answer
  by pressing a button and reading an error.

===============================================================================
ENDPOINT -> ACTION MAP (what F8.4 decorates)
===============================================================================
Legend: ``admin`` = canonical admin-or-above floor (destructive default),
``member`` = any authenticated non-reader, ``*`` = destructive registry entry.

routers/projects.py (mounted at /api)
    POST   /api/projects                     -> project:create            member
    PUT    /api/projects/{project_id}        -> project:update            member
                                                                  (+ router's own owner/admin roster check)
    DELETE /api/projects/{project_id}        -> project:delete *          admin   <-- WAS UNGATED

routers/crud.py :: projects_router (same /api prefix; module currently
unmounted by app_factory - decorated anyway so mounting it cannot regress)
    POST   /api/projects/                    -> project:create            member
    PUT    /api/projects/{project_id}        -> project:update            member
    DELETE /api/projects/{project_id}        -> project:delete *          admin

routers/crud.py :: deployments_router (the MOUNTED deployments surface) and
routers/deployments.py (standalone twin, not mounted today)
    POST   /api/deployments/{project_id}                 -> deployment:create    member
    PUT    /api/deployments/{project_id}/{dep_id}        -> deployment:update    member
    DELETE /api/deployments/{project_id}/{dep_id}        -> deployment:teardown * admin
    POST   /api/deployments/{project_id}/{dep_id}/cancel -> deployment:cancel    member

routers/tofu.py (prefix /api/tofu)
    POST   /{session_id}/{stage}             -> tofu:apply * / tofu:destroy * /
                                               tofu:stage                   member
                                               (resolver picks by stage name;
                                                apply/destroy carry a written
                                                floor note in the policy table)
    POST   /{session_id}/plan/approve        -> tofu:plan-approve           member
    POST   /{session_id}/plan/revoke         -> tofu:plan-revoke            member
    POST   /{session_id}/revert              -> tofu:rollback *             member
    POST   /{session_id}/rollback            -> tofu:rollback *             member
    POST   /{session_id}/sim-template        -> tofu:simulate               member
    POST   /{session_id}/sim-verify          -> tofu:simulate               member
    POST   /{session_id}/sim-destroy         -> tofu:simulate               member
    POST   /{session_id}/sim-policy          -> tofu:simulate               member

routers/state.py (prefix /api/state)
    POST   /backends/provision                       -> state:backend-provision   member
    PATCH  /{project_id}/backend                     -> state:backend-update      member
    POST   /backends/encryption/provision            -> state:encryption-provision member
    PATCH  /backends/{project_id}/encryption         -> state:encryption-update   member
    POST   /backends/{project_id}/encryption/rotate  -> state:encryption-rotate   member
    POST   /{project_id}/versions/snapshot           -> state:snapshot            member
    POST   /{project_id}/versions/{version_id}/restore -> state:restore *         member
    POST   /{session_id}/checkpoint                  -> state:checkpoint          member
    POST   /{session_id}/restore                     -> state:restore *           member
    DELETE /{session_id}                             -> state:delete *            admin

routers/drift.py (prefix /api/drift)
    POST   /scans                     -> drift:scan          member
    GET    /scans                     -> read-exempt         (org-scoped ledger
                                                history; a GET reads, it does
                                                not queue work - see the ALL-GET
                                                exemption below)
    POST   /scans/cm                  -> drift:scan          member
    POST   /shadow-infra/scan         -> drift:scan          member
    POST   /events/{event_id}/ack     -> drift:acknowledge   member
    POST   /events/{event_id}/snooze  -> drift:snooze        member
    POST   /events/{event_id}/resolve -> drift:resolve       member
    PATCH  /events/{event_id}          -> drift:resolve       member  (waive/dismiss act)

routers/gates.py (prefix /api/gates)
    POST   /run /g3 /g4 /critique     -> gate:run            member

routers/approvals.py (mounted UNDER /api/remediation)
    POST   /change-windows                    -> change-window:create    admin
    DELETE /change-windows/{window_id}        -> change-window:delete *  admin
    POST   /escalations/{escalation_id}/resolve -> remediation:resolve-escalation admin

routers/license.py (prefix /api/license)
    DELETE /api/license                      -> license:deactivate *     admin
                                               (already ``require_admin``; the
                                                ability keeps ONE vocabulary)

routers/idp_mapping.py (prefix /api/idp-mappings, F8.7)
    POST   /api/idp-mappings                 -> identity:mapping-manage  admin
    PUT    /api/idp-mappings/{mapping_id}    -> identity:mapping-manage  admin
    DELETE /api/idp-mappings/{mapping_id}    -> identity:mapping-manage  admin
                                               (READS stay undecorated: seeing
                                                the mapping is how an operator
                                                explains a role greeting)

routers/orgs.py :: SCIM credentials (P5.4 / F8.10)
    GET    /api/orgs/{org_id}/scim-token            -> identity:scim-token-manage  admin
    POST   /api/orgs/{org_id}/scim-token            -> identity:scim-token-manage  admin
    DELETE /api/orgs/{org_id}/scim-token/{token_id} -> identity:scim-token-manage  admin
                                               (minting a tenant-wide MACHINE
                                                credential is privilege shaping;
                                                the /scim/v2 endpoints it unlocks
                                                authenticate with that credential
                                                instead of a JWT, so they carry no
                                                ability of their own)

routers/recipe_gallery.py (prefix /api/recipes, P5.6)
    POST   /api/recipes                        -> recipe:submit            member
                                               (lands PENDING - submission is
                                                not publication)
    POST   /api/recipes/{recipe_id}/moderate   -> recipe:moderate           admin
    GET    /api/recipes/pending                -> recipe:moderate           admin
                                               (the queue IS the moderation
                                                surface; readers never see it)

Registry entries with NO route yet (contractual, for F8.5/F8.8/F8.6):
``project:archive``, ``org:member-remove``, ``org:invite-revoke``.

===============================================================================
EXEMPTIONS - routes deliberately LEFT UNDECORATED, and why
===============================================================================
Every exemption below already enforces authorization of its own, usually with
a purpose-built error taxonomy that clients branch on. Stacking a blanket
403 in front of it would not add protection - it would REPLACE a precise,
auditable refusal with a generic one and break contracts the platform ships.

* ALL ``GET`` routes. Reads stay role-readable (plan §F8.4); the ability map
  exposes read actions for the FE but no router is gated on them.
* ``routers/cm.py`` (bindings, runs, verify, preview, repo-check) - the router
  raises ``CM_MANAGER_REQUIRED`` from its own roster probe; its suite pins that
  code and asserts nothing was written.
* ``routers/remediation.py`` ``POST /proposals`` - ``REMEDIATION_MANAGER_REQUIRED``.
* ``routers/import_.py`` ``POST /sessions`` - ``IMPORT_MANAGER_REQUIRED``
  (brownfield adoption is a manager activity by design).
* ``routers/approvals.py`` decision verbs ``/approve``, ``/reject``,
  ``/escalate`` - standing here is a DOMAIN rule, not a role: an emergency
  responder on the roster may approve outside a change window, self-approval
  is refused, and each refusal carries its own code
  (``REMEDIATION_MANAGER_REQUIRED`` / ``SELF_APPROVAL_FORBIDDEN`` /
  ``CHANGE_WINDOW_CLOSED``). A blanket admin floor would LOCK OUT the very
  responders the design exists to empower. ``remediation:approve`` stays in the
  registry so the FE and the F8.8 audit sweep can still name the action.
* ``routers/crud.py`` ``team_members_router`` - ``check_admin_or_owner`` reads
  the project roster (the DB is the authZ source of truth); the token role is
  frequently poorer than the roster role, so a token-based floor would refuse
  legitimate project admins. ``member:*`` registry entries are the contract
  for the F8.5 org routes, which have no legacy roster to reconcile with.
* ``routers/state.py`` ``POST /{project_id}/locks/force-unlock`` - already
  admin-gated by ``_require_admin_principal`` with the structured
  ``state_backend_admin_required`` refusal.
* Provider-signed inbound webhooks (``routers/monitoring_webhooks.py``),
  ``/api/auth/*``, health/readiness and the OpenAPI surface: they authenticate
  by signature or must answer before an identity exists (see
  ``middleware/org_context.py`` exemptions).
* WebSocket routes (``routers/ws_pipeline.py``) authenticate on the handshake
  (``utils/ws_auth.py``); FastAPI route dependencies do not run for them.

ENVIRONMENT CONSTRAINTS
-----------------------
A destructive action may demand a HIGHER floor in a sensitive environment
(today: ``production``). The target environment is supplied by
:meth:`resolve_environment` - ``request.state.environment`` first, then the
``X-Environment`` header, then the ``environment`` query parameter. An
UNDECLARED environment keeps the plain floor: refusing to guess is correct, but
punishing a client for silence would break every existing caller. Servers that
know the target (a deployment aimed at production) should set
``request.state.environment`` explicitly rather than trusting a header.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from middleware.auth_middleware import verify_token
from services.permissions import (
    ALL_ACTIONS,
    InsufficientPermission,
    RoleEvidence,
    can,
    is_destructive,
    required_role,
    resolve_effective_role,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/abilities", tags=["abilities"])

#: Where the deployment target may be declared (checked in this order).
ENVIRONMENT_STATE_ATTRIBUTE = "environment"
ENVIRONMENT_HEADER = "x-environment"
ENVIRONMENT_QUERY_PARAMETER = "environment"

#: Header the platform already uses for the ACTIVE project (tenant middleware).
PROJECT_HEADER = "x-project-id"

#: Selector shapes accepted by :func:`require_ability`.
ActionSelector = Callable[[Request], str]
ValueSelector = Callable[[Request], str | None]


# ---------------------------------------------------------------------------
# Context resolution
# ---------------------------------------------------------------------------


def resolve_environment(request: Request) -> str | None:
    """Declared deployment target for this request, or ``None`` when unknown."""
    declared = getattr(request.state, ENVIRONMENT_STATE_ATTRIBUTE, None)
    if declared:
        return str(declared)
    header = request.headers.get(ENVIRONMENT_HEADER)
    if header:
        return str(header)
    query = request.query_params.get(ENVIRONMENT_QUERY_PARAMETER)
    if query:
        return str(query)
    return None


def resolve_project_hint(request: Request) -> str | None:
    """Active project for override resolution.

    ``request.state.project_id`` (set by the tenant middleware from verified
    claims/header) wins; the header is consulted only as the middleware's own
    fallback. This value NARROWS a lookup - it never widens a permission: a
    project the caller has no override on simply contributes nothing, and the
    token/membership role decides.
    """
    scoped = getattr(request.state, "project_id", None)
    if scoped:
        return str(scoped)
    header = request.headers.get(PROJECT_HEADER)
    return str(header) if header else None


def resolve_org(request: Request) -> str | None:
    """Organisation from the F8.2 context (VERIFIED claims/membership only)."""
    from middleware.org_context import current_org_id

    return current_org_id(request)


# ---------------------------------------------------------------------------
# Enforcement decorator
# ---------------------------------------------------------------------------


def _refusal(exc: InsufficientPermission) -> HTTPException:
    """Structured 403 in the platform's envelope (clients branch on ``code``)."""
    facts = exc.as_dict()
    verb = "perform" if not facts["destructive"] else "carry out the destructive action"
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error": "FORBIDDEN",
            "message": (
                f"Your role ({facts['role']}) may not {verb} '{facts['action']}' - "
                f"{facts['required_role']} or higher is required."
            ),
            "code": "INSUFFICIENT_PERMISSIONS",
            "error_class": "insufficient_permissions",
            "action": facts["action"],
            "role": facts["role"],
            "required_role": facts["required_role"],
            "environment": facts["environment"],
            "destructive": facts["destructive"],
        },
    )


def _audit_destructive(
    request: Request,
    token: dict[str, Any],
    action: str,
    evidence: Any,
    environment: str | None,
) -> None:
    """F8.8 sweep: audit row for a DESTRUCTIVE action that was ALLOWED.

    Refusals are already logged (structured warning below); this covers the
    other half of the trail - WHO carried out a destroying action, under
    which effective role, in which org/environment. The registry
    (``services.permissions.DESTRUCTIVE_ACTIONS``) is the single source:
    hooking the enforcement choke point audits EVERY decorated destructive
    route instead of sprinkling calls across call sites. Absorb-everything
    contract: ``services.audit`` never raises, and this wrapper absorbs the
    residual (context resolution glitches) so observing can never sink the
    request it watches.
    """
    try:
        from middleware.org_context import current_org_id
        from services.audit import log_admin_action

        actor = token.get("uid") if isinstance(token, dict) else None
        org = getattr(evidence, "org_id", None) or current_org_id(request)
        log_admin_action(
            actor or "?",
            org,
            action,
            "endpoint",
            f"{request.method} {request.url.path}",
            {
                "role": getattr(evidence, "role", None),
                "role_source": getattr(evidence, "source", None),
                "environment": environment,
                "project_id": getattr(evidence, "project_id", None),
                "destructive": True,
            },
            ip=request.client.host if request.client else None,
            ua=request.headers.get("user-agent"),
        )
    except Exception:  # absorb-all: observing must never sink the request
        logger.debug("ability audit sweep failed for %s", action, exc_info=True)


def require_ability(
    action: str | ActionSelector,
    *,
    environment: str | ValueSelector | None = None,
    project_id: str | ValueSelector | None = None,
    org_id: str | ValueSelector | None = None,
    repository: Any = None,
) -> Callable[..., Any]:
    """Build a dependency refusing callers below ``action``'s floor.

    Args:
        action: ``"subject:verb"`` - or a selector receiving the :class:`Request`
            for routes whose meaning depends on a path parameter (the OpenTofu
            stage endpoint maps ``apply``/``destroy`` to their own actions).
        environment/project_id/org_id: Static override or a selector computing
            the value from the request. Defaults: declared environment, active
            project, F8.2 org context.
        repository: Injection seam for tests (defaults to the org singleton).

    Returns:
        A FastAPI dependency yielding the verified token, exactly like
        ``require_admin`` - so it composes with existing signatures unchanged.
    """

    async def _dependency(
        request: Request,
        # ``Annotated`` rather than ``= Depends(...)``: identical injection
        # semantics (still keyed on the very ``verify_token`` object handlers
        # override), but the call sits in the ANNOTATION, not in an argument
        # default evaluated once at import time.
        token: Annotated[dict[str, Any], Depends(verify_token)],
    ) -> dict[str, Any]:
        resolved_action = action(request) if callable(action) else str(action)
        env = _pick(environment, request, resolve_environment)
        project = _pick(project_id, request, resolve_project_hint)
        org = _pick(org_id, request, resolve_org)

        evidence = resolve_effective_role(
            token, project_id=project, org_id=org, repository=repository
        )
        if not can(token, resolved_action, environment=env, evidence=evidence):
            logger.warning(
                "ability denied: user=%s action=%s role=%s(%s) env=%s",
                token.get("uid") if isinstance(token, dict) else "?",
                resolved_action,
                evidence.role,
                evidence.source,
                env,
            )
            raise _refusal(
                InsufficientPermission(
                    action=resolved_action,
                    role=evidence.role,
                    required=required_role(resolved_action, env),
                    environment=env,
                    destructive=is_destructive(resolved_action),
                )
            )

        # Handlers can reuse the resolution instead of paying for a second
        # lookup.
        request.state.ability_evidence = evidence
        request.state.ability_action = resolved_action

        # F8.8: every ALLOWED destructive action lands an audit row here -
        # the registry-driven single choke point (see _audit_destructive).
        if is_destructive(resolved_action):
            _audit_destructive(request, token, resolved_action, evidence, env)
        return token

    return _dependency


def _pick(
    selector: str | ValueSelector | None,
    request: Request,
    default: Callable[[Request], str | None],
) -> str | None:
    if selector is None:
        return default(request)
    if callable(selector):
        return selector(request)
    return str(selector)


# ---------------------------------------------------------------------------
# GET /api/abilities/me
# ---------------------------------------------------------------------------


@router.get("/me")
async def my_abilities(
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Everything the dashboard needs to draw the right buttons.

    Shape (stable contract, consumed by ``platform/frontend/hooks/useAbilities.ts``)::

        {
          "can":        {"project:delete": false, ...},   # every declared action
          "role":       "member",                          # canonical vocabulary
          "overrides":  [{"project_id": "...", "role": "admin"}],
          "role_source": "jwt" | "membership" | "override" | "none",
          "presented_role": "<raw token spelling>",
          "environment": "production" | null,
          "destructive": {"project:delete": true, ...}
        }

    Scoped to the caller's ORG and (when known) their active PROJECT through the
    F8.2 context - never through a client-supplied org id.
    """
    project = resolve_project_hint(request)
    org = resolve_org(request)
    environment = resolve_environment(request)

    evidence: RoleEvidence = resolve_effective_role(
        token, project_id=project, org_id=org
    )
    capabilities = {
        action: can(token, action, environment=environment, evidence=evidence)
        for action in ALL_ACTIONS
    }
    return {
        "can": capabilities,
        "role": evidence.role,
        "overrides": list(evidence.overrides),
        "role_source": evidence.source,
        "presented_role": evidence.presented,
        "environment": environment,
        "project_id": evidence.project_id,
        "org_id": evidence.org_id,
        "destructive": {action: is_destructive(action) for action in ALL_ACTIONS},
    }


__all__ = [
    "my_abilities",
    "require_ability",
    "resolve_environment",
    "resolve_org",
    "resolve_project_hint",
    "router",
]
