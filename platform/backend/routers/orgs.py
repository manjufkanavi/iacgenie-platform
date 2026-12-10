# SPDX-License-Identifier: MPL-2.0
"""Organisations, members, invitations and role overrides (EVOLUTION-PLAN F8.5).

THE SURFACE
-----------
``orgs_router`` (``/api/orgs``)::

    GET    /api/orgs                                list MY organisations
    POST   /api/orgs                                create (caller becomes owner)
    GET    /api/orgs/{org_id}/members               paginated member list
    PATCH  /api/orgs/{org_id}/members/{user_id}     role change (admin+)
    DELETE /api/orgs/{org_id}/members/{user_id}     remove member / self-leave
    GET    /api/orgs/{org_id}/invitations           pending invites (admin+)
    POST   /api/orgs/{org_id}/invitations           issue invite + email (admin+)
    DELETE /api/orgs/{org_id}/invitations/{iid}     revoke pending invite (admin+)
    GET    /api/orgs/{org_id}/overrides             per-project role overrides
    PUT    /api/orgs/{org_id}/overrides/{uid}/{pid} grant/replace override
    DELETE /api/orgs/{org_id}/overrides/{uid}/{pid} withdraw override
    GET    /api/orgs/{org_id}/scim-token            SCIM credentials (admin+)
    POST   /api/orgs/{org_id}/scim-token            ISSUE one (admin+, shown once)
    DELETE /api/orgs/{org_id}/scim-token/{tid}      revoke a credential (admin+)

``invitations_router`` (``/api/invitations``)::

    POST   /api/invitations/{token}/accept          redeem an invite token

AUTHORIZATION - TWO LAYERS, BOTH MEANINGFUL
-------------------------------------------
1. :func:`routers.abilities.require_ability` (F8.4) on every MUTATING route:
   the caller's EFFECTIVE role (JWT + org membership + overrides, resolved by
   ``services.permissions``) must meet the action's floor BEFORE the handler
   runs. Read routes enforce their floor in-handler instead (the registry has
   no read actions to hang a decorator on).
2. An org-local check inside each handler: the ability layer evaluates the
   AMBIENT org (``request.state.org_id`` from F8.2 context), while these routes
   name their target org in the PATH. A platform admin in org A must not steer
   org B just because their token says "admin" - so handlers re-check the
   caller's membership role IN THE TARGET ORG (platform operators keep their
   cross-org bypass, mirroring ``services.permissions`` policy).

The DELETE member route spans two abilities - removing SOMEONE ELSE is
``org:member-remove`` (admin floor, destructive) while leaving YOURSELF is
``org:self-leave`` (any role). :func:`_capture_actor` runs ahead of
:func:`_member_removal_action` (FastAPI resolves ``dependencies`` in declared
order) so the selector can compare the verified caller against the path.

INVITES
-------
Tokens are ``secrets.token_urlsafe(32)``; only the SHA-256 hash is persisted
(``repositories/org_repository`` owns that). Redemption is race-safe inside
the repository transaction (``SELECT ... FOR UPDATE`` + conditional
``accepted_at`` stamp), and every refusal leaves the org implicitly bound by
the invitation row - a token can never admit somebody into the WRONG org.
Delivery rides :mod:`services.email_service` (SendGrid or SMTP2GO REST, F8.5);
with no provider key configured the invite is still ISSUED and the mail merely
logs "would send" - issuance never 500s on a missing mailbox provider.

ERROR CODING (§8 reference-coded errors)
----------------------------------------
Every failure answers ``{"error": <LABEL>, "message": ..., "code": <CODE>}``
with codes: ``ORG_NOT_FOUND`` (404), ``ORGANIZATION_SLUG_TAKEN`` (409),
``INVALID_ORG_ROLE`` (422), ``LAST_OWNER_PROTECTED`` (422),
``MEMBER_NOT_FOUND`` (404), ``INSUFFICIENT_PERMISSIONS`` (403),
``INVITATION_ALREADY_PENDING`` (409), ``INVITATION_NOT_FOUND`` (404),
``INVITATION_NOT_PENDING`` (409), ``INVITATION_REJECTED`` (400, sub-coded
``invalid_token`` / ``expired`` / ``already_accepted`` / ``revoked`` /
``email_mismatch``), ``PROJECT_NOT_IN_ORGANIZATION`` (404),
``OVERRIDE_NOT_FOUND`` (404).
"""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from middleware.auth_middleware import verify_token
from repositories.org_repository import (
    DEFAULT_INVITE_TTL_DAYS,
    InvalidRoleError,
    InviteError,
    OrgRepository,
    get_org_repository,
    normalize_email,
)
from routers.abilities import require_ability
from scim.errors import ScimApiError
from scim.tokens import ScimTokenRepository, token_view
from services.audit import log_admin_action
from services.permissions import (
    CANONICAL_ADMIN,
    is_platform_operator,
    role_rank,
    user_identifier,
)

logger = logging.getLogger(__name__)

orgs_router = APIRouter(prefix="/api/orgs", tags=["orgs"])
invitations_router = APIRouter(prefix="/api/invitations", tags=["invitations"])

#: Pagination bounds - §8 forbids unbounded ``limit=1000`` style listings.
PAGE_SIZE_DEFAULT = 50
PAGE_SIZE_MAX = 200

#: Roles an admin may ASSIGN via membership/invite/override endpoints.
#: ``owner`` is withheld: ownership TRANSFER (two-row dance) is deliberately
#: out of F8.5 scope - a stray PATCH must never mint a second owner.
_ASSIGNABLE_ROLES: tuple[str, ...] = ("admin", "member", "viewer")

#: Where the invite ACCEPT LINK points (dashboard route, F8.6 renders it).
INVITE_BASE_URL_FALLBACK = "http://localhost:5173"


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class OrganizationCreate(BaseModel):
    """POST /api/orgs body."""

    name: str = Field(..., min_length=1, max_length=120)
    slug: str | None = Field(None, max_length=120)


class MemberRoleUpdate(BaseModel):
    """PATCH /api/orgs/{id}/members/{uid} body."""

    role: str = Field(..., min_length=1, max_length=32)


class InvitationCreate(BaseModel):
    """POST /api/orgs/{id}/invitations body."""

    email: str = Field(..., min_length=3, max_length=320)
    role: str = Field("member", min_length=1, max_length=32)
    project_id: str | None = Field(None, max_length=255)


class OverrideRoleUpdate(BaseModel):
    """PUT /api/orgs/{id}/overrides/{uid}/{pid} body."""

    role: str = Field(..., min_length=1, max_length=32)


class ScimTokenCreate(BaseModel):
    """POST /api/orgs/{id}/scim-token body (P5.4)."""

    name: str = Field(..., min_length=1, max_length=120)


# ---------------------------------------------------------------------------
# Injection seam + identity capture
# ---------------------------------------------------------------------------


def get_org_repository_dep() -> OrgRepository:
    """FastAPI dependency wrapping the repository singleton (test seam)."""
    return get_org_repository()


RepoDep = Annotated[OrgRepository, Depends(get_org_repository_dep)]


def get_scim_token_repository_dep(
    repo: Annotated[OrgRepository, Depends(get_org_repository_dep)],
) -> ScimTokenRepository:
    """SCIM credential store sharing the ORG REPOSITORY'S ENGINE (P5.4).

    One pool for the tenancy tables and their SCIM satellites - and the reason a
    test can hand the whole surface a single fake.
    """
    return ScimTokenRepository(engine=repo.engine)


ScimTokensDep = Annotated[
    ScimTokenRepository, Depends(get_scim_token_repository_dep)
]


def _capture_actor(
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Stash the verified caller on ``request.state`` for the action selector.

    Declared BEFORE ``require_ability(...)`` in route ``dependencies`` -
    FastAPI resolves that list in order - so :func:`_member_removal_action`
    can contrast the caller with the path's ``user_id``.
    """
    request.state.actor_uid = user_identifier(token)
    return token


def _member_removal_action(request: Request) -> str:
    """Pick the ability for DELETE member: self-leave vs removal of others."""
    actor = str(getattr(request.state, "actor_uid", "") or "")
    target = str(request.path_params.get("user_id", "") or "")
    if actor and actor == target:
        return "org:self-leave"
    return "org:member-remove"


# ---------------------------------------------------------------------------
# Errors, paging, views
# ---------------------------------------------------------------------------


def _http_error(
    status_code: int, label: str, code: str, message: str, **extra: Any
) -> HTTPException:
    """Reference-coded error envelope (§8): clients branch on ``code``."""
    return HTTPException(
        status_code=status_code,
        detail={"error": label, "message": message, "code": code, **extra},
    )


def _paginate(
    items: list[dict[str, Any]], limit: int, offset: int
) -> dict[str, Any]:
    return {
        "items": items[offset : offset + limit],
        "total": len(items),
        "limit": limit,
        "offset": offset,
    }


def _org_view(row: dict[str, Any], role: str | None = None) -> dict[str, Any]:
    view = {
        "id": str(row.get("id")),
        "name": row.get("name"),
        "slug": row.get("slug"),
        "plan": row.get("plan"),
        "created_at": row.get("created_at"),
    }
    if role is not None:
        view["role"] = role
    return view


def _member_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": row.get("user_id"),
        "email": row.get("user_email") or row.get("email"),
        "name": row.get("user_name") or row.get("name"),
        "role": row.get("role"),
        "joined_at": row.get("created_at"),
    }


def _invitation_view(row: dict[str, Any]) -> dict[str, Any]:
    """Never leaks ``token_hash`` - the plaintext token never existed here."""
    return {
        "id": str(row.get("id")),
        "email": row.get("email"),
        "role": row.get("role"),
        "project_id": str(row["project_id"]) if row.get("project_id") else None,
        "status": "pending",
        "invited_by": str(row["invited_by"]) if row.get("invited_by") else None,
        "expires_at": row.get("expires_at"),
        "created_at": row.get("created_at"),
    }


def _override_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": row.get("user_id"),
        "user_email": row.get("user_email"),
        "project_id": str(row.get("project_id") or row.get("override_project_id")),
        "role": row.get("role"),
        "granted_by": str(row["granted_by"]) if row.get("granted_by") else None,
        "created_at": row.get("created_at"),
    }


# ---------------------------------------------------------------------------
# Org-local authorization helpers (layer 2 - see module docstring)
# ---------------------------------------------------------------------------


def _org_or_404(repo: OrgRepository, org_id: str) -> dict[str, Any]:
    try:
        org = repo.get_organization(str(org_id))
    except Exception:  # noqa: BLE001 - bad UUID trips the CAST: absent
        org = None
    if org is None:
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "ORG_NOT_FOUND",
            f"Organization {org_id} does not exist.",
        )
    return org


def _require_org_role(
    repo: OrgRepository,
    token: dict[str, Any],
    org_id: str,
    minimum: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Target-org membership gate. Returns ``(org_row, membership|None)``.

    Non-members get 404 ``ORG_NOT_FOUND`` (existence-hiding: an org id is not
    a secret worth confirming to strangers); members below ``minimum`` get
    403 ``INSUFFICIENT_PERMISSIONS``. Platform operators keep the
    cross-org bypass that ``services.permissions`` grants them.
    """
    org = _org_or_404(repo, org_id)
    uid = user_identifier(token)
    if is_platform_operator(token):
        return org, None
    membership = repo.get_membership(str(org["id"]), uid)
    if membership is None:
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "ORG_NOT_FOUND",
            "Organization not found (or you are not a member of it).",
        )
    if minimum is not None and role_rank(membership.get("role")) < role_rank(minimum):
        raise _http_error(
            status.HTTP_403_FORBIDDEN,
            "FORBIDDEN",
            "INSUFFICIENT_PERMISSIONS",
            f"Role '{membership.get('role')}' may not manage this organization - "
            f"'{minimum}' or higher is required.",
            required_role=minimum,
        )
    return org, membership


def _validated_assignable_role(raw: str) -> str:
    role = (raw or "").strip().lower()
    if role not in _ASSIGNABLE_ROLES:
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "INVALID_ORG_ROLE",
            f"role must be one of {_ASSIGNABLE_ROLES} (ownership transfer is not "
            f"supported by this endpoint); got {raw!r}.",
        )
    return role


def _sole_owner_block(target_role: Any, members: list[dict[str, Any]]) -> bool:
    """True when acting on ``target_role`` would strand the LAST owner."""
    if str(target_role or "").lower() != "owner":
        return False
    owners = [m for m in members if str(m.get("role", "")).lower() == "owner"]
    return len(owners) <= 1


def _slugify(value: str) -> str:
    """URL-safe slug: lowercase alphanumerics, single hyphens, bounded."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return (cleaned[:80].strip("-")) or "org"


def _reserve_unique_slug(repo: OrgRepository, desired: str) -> str:
    """Deterministic ``desired[-2]``, ``desired[-3]``... collision dodge."""
    candidate = desired
    for attempt in range(100):
        candidate = desired if attempt == 0 else f"{desired}-{attempt + 1}"
        try:
            if repo.get_organization_by_slug(candidate) is None:
                return candidate
        except Exception:  # noqa: BLE001 - probe outage != 409
            break
    raise _http_error(
        status.HTTP_409_CONFLICT,
        "CONFLICT",
        "ORGANIZATION_SLUG_TAKEN",
        f"Could not allocate a unique slug for {desired!r}.",
    )


def _invite_accept_url(token: str) -> str:
    """Dashboard accept-link: ``{BASE}/invite/{token}`` (F8.6 renders BASE)."""
    base = (
        os.getenv("INVITE_BASE_URL", "")
        or os.getenv("FRONTEND_BASE_URL", "")
        or INVITE_BASE_URL_FALLBACK
    ).rstrip("/")
    return f"{base}/invite/{token}"


# ---------------------------------------------------------------------------
# Auditing
# ---------------------------------------------------------------------------

# F8.8: the inline raw-INSERT trail that lived here is REPLACED by the
# centralised writer (:func:`services.audit.log_admin_action`, migration
# 044 added ``audit_logs.org_id``). This module keeps a thin wrapper only
# because its routes speak in ``Request`` objects and repository engines;
# every row now carries the target org id.


def _write_audit(
    repo: OrgRepository,
    *,
    user_id: str,
    org_id: str | None,
    action: str,
    resource_type: str,
    resource_id: str | None,
    details: dict[str, Any],
    request: Request | None = None,
) -> None:
    """Best-effort audit row through the CENTRAL F8.8 writer. NEVER raises.

    Executed on the repository's engine (co-located pool - see the property
    docstring in ``repositories/org_repository``). Deliberately token-free:
    invitation facts are audited, secrets are not.
    """
    log_admin_action(
        user_id,
        org_id,
        action,
        resource_type,
        resource_id,
        details,
        ip=(request.client.host if request and request.client else None),
        ua=(request.headers.get("user-agent") if request else None),
        engine=repo.engine,
    )


# ===========================================================================
# Organisations
# ===========================================================================


@orgs_router.get("")
async def list_my_organizations(
    repo: RepoDep,
    token: Annotated[dict[str, Any], Depends(verify_token)],
    limit: int = Query(PAGE_SIZE_DEFAULT, ge=1, le=PAGE_SIZE_MAX),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """The caller's organisations (powers the F8.6 org switcher)."""
    uid = user_identifier(token)
    rows = repo.list_user_organizations(uid)
    page = _paginate(rows, limit, offset)
    page["items"] = [
        _org_view(row, role=row.get("member_role")) for row in page["items"]
    ]
    return page


@orgs_router.post("", status_code=status.HTTP_201_CREATED)
async def create_organization(
    body: OrganizationCreate,
    repo: RepoDep,
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Create an organisation; the caller becomes its OWNER.

    Authentication-only on purpose: ability floors are DERIVED from org
    memberships, so gating creation behind one would be circular - the very
    first org of a fresh install must be creatable before any membership
    exists. Everything downstream of membership is ability-gated.
    """
    uid = user_identifier(token)
    name = (body.name or "").strip()
    if not name:
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "INVALID_ORG_NAME",
            "Organization name is required.",
        )
    desired = _slugify(body.slug or "") if (body.slug or "").strip() else _slugify(name)
    slug = _reserve_unique_slug(repo, desired)
    try:
        org = repo.create_organization(name=name, slug=slug)
        repo.upsert_member(str(org["id"]), uid, "owner")
    except IntegrityError as exc:
        # Lost the slug race despite the pre-check: the UNIQUE constraint wins.
        logger.warning("org slug race on %r: %s", slug, exc)
        raise _http_error(
            status.HTTP_409_CONFLICT,
            "CONFLICT",
            "ORGANIZATION_SLUG_TAKEN",
            f"Organization slug {slug!r} is already taken.",
        ) from exc
    # Root tenant event - audited with the NEW org as its scope.
    _write_audit(
        repo,
        user_id=uid,
        org_id=str(org.get("id")),
        action="org.create",
        resource_type="organization",
        resource_id=str(org.get("id")),
        details={"name": name, "slug": slug, "role": "owner"},
        request=request,
    )
    return _org_view(org, role="owner")


# ===========================================================================
# Members
# ===========================================================================


@orgs_router.get("/{org_id}/members")
async def list_members(
    org_id: str,
    repo: RepoDep,
    token: Annotated[dict[str, Any], Depends(verify_token)],
    limit: int = Query(PAGE_SIZE_DEFAULT, ge=1, le=PAGE_SIZE_MAX),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """Paginated member roster; any member of the org may read it."""
    _require_org_role(repo, token, org_id)
    rows = repo.list_members(str(org_id))
    page = _paginate(rows, limit, offset)
    page["items"] = [_member_view(row) for row in page["items"]]
    return page


@orgs_router.patch(
    "/{org_id}/members/{user_id}",
    dependencies=[Depends(require_ability("member:update"))],
)
async def update_member_role(
    org_id: str,
    user_id: str,
    body: MemberRoleUpdate,
    repo: RepoDep,
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Change a member's role (org admin+).

    Guards: ``owner`` is not assignable here (transfer out of scope), and the
    LAST owner can never be demoted - including by themselves (the
    ``LAST_OWNER_PROTECTED`` 422 covers both readings of "no self-demote
    from sole owner").
    """
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    new_role = _validated_assignable_role(body.role)
    target = repo.get_membership(str(org_id), str(user_id))
    if target is None:
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "MEMBER_NOT_FOUND",
            f"User {user_id} is not a member of this organization.",
        )
    members = repo.list_members(str(org_id))
    if _sole_owner_block(target.get("role"), members):
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "LAST_OWNER_PROTECTED",
            "The last owner cannot change role - promote another owner first.",
        )
    updated = repo.upsert_member(str(org_id), str(user_id), new_role)
    # Privileged tenant mutation - audited in the target org.
    _write_audit(
        repo,
        user_id=user_identifier(token),
        org_id=str(org_id),
        action="org.member.role_changed",
        resource_type="org_membership",
        resource_id=f"{org_id}:{user_id}",
        details={
            "org_id": org_id,
            "user_id": user_id,
            "from_role": target.get("role"),
            "to_role": new_role,
        },
        request=request,
    )
    return _member_view({**updated, "user_email": target.get("user_email")})


@orgs_router.delete(
    "/{org_id}/members/{user_id}",
    dependencies=[
        Depends(_capture_actor),
        Depends(require_ability(_member_removal_action)),
    ],
)
async def remove_member(
    org_id: str,
    user_id: str,
    repo: RepoDep,
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Remove a member (org admin+) or LEAVE yourself (any role).

    Self-leave is allowed for anybody EXCEPT the last owner (422
    ``LAST_OWNER_PROTECTED``) - an org must never end up owner-less.
    """
    actor_uid = user_identifier(token)
    is_self = actor_uid == str(user_id)
    if is_self:
        # Leave path: membership is the only prerequisite; no admin floor.
        _require_org_role(repo, token, org_id)
    else:
        _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    target = repo.get_membership(str(org_id), str(user_id))
    if target is None:
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "MEMBER_NOT_FOUND",
            f"User {user_id} is not a member of this organization.",
        )
    members = repo.list_members(str(org_id))
    if _sole_owner_block(target.get("role"), members):
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "LAST_OWNER_PROTECTED",
            "The last owner cannot be removed - promote another owner first.",
        )
    repo.remove_member(str(org_id), str(user_id))
    # Removals AND voluntary exits are audited alike, in the target org.
    _write_audit(
        repo,
        user_id=actor_uid,
        org_id=str(org_id),
        action="org.member.left" if is_self else "org.member.removed",
        resource_type="org_membership",
        resource_id=f"{org_id}:{user_id}",
        details={"org_id": org_id, "user_id": user_id, "self": is_self},
        request=request,
    )
    return {"removed": True, "org_id": org_id, "user_id": user_id, "self": is_self}


# ===========================================================================
# Invitations
# ===========================================================================


@orgs_router.get("/{org_id}/invitations")
async def list_invitations(
    org_id: str,
    repo: RepoDep,
    token: Annotated[dict[str, Any], Depends(verify_token)],
    limit: int = Query(PAGE_SIZE_DEFAULT, ge=1, le=PAGE_SIZE_MAX),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """PENDING invitations only (admin+); consumed/revoked/expired excluded."""
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    now = datetime.now(UTC)
    rows = []
    for row in repo.list_invitations(str(org_id), include_consumed=False):
        expires_at = row.get("expires_at")
        if isinstance(expires_at, datetime):
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at <= now:
                continue  # expired-but-not-revoked is not actionable anymore
        rows.append(_invitation_view(row))
    return _paginate(rows, limit, offset)


@orgs_router.post(
    "/{org_id}/invitations",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_ability("member:invite"))],
)
async def create_invitation(
    org_id: str,
    body: InvitationCreate,
    repo: RepoDep,
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Issue a 7-day single-use invite and email the accept link (admin+).

    The plaintext token (``secrets.token_urlsafe(32)``) is generated and
    handed to the mail transport ONLY - it is never stored (SHA-256 hash
    instead, see the repository) and never echoed in this response. A second
    pending invite for the same address is a 409, not a silent replacement.
    """
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    role = _validated_assignable_role(body.role)
    email = normalize_email(body.email)
    if "@" not in email:
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "INVALID_INVITE_EMAIL",
            f"{body.email!r} is not a valid email address.",
        )
    # Duplicate-pending guard: the repository would happily REPLACE a pending
    # invite (resend semantics); the API contract demands an explicit 409.
    for existing in repo.list_invitations(str(org_id), include_consumed=False):
        if normalize_email(str(existing.get("email", ""))) == email:
            raise _http_error(
                status.HTTP_409_CONFLICT,
                "CONFLICT",
                "INVITATION_ALREADY_PENDING",
                f"A pending invitation for {email} already exists - revoke it "
                f"before issuing a new one.",
                invitation_id=str(existing.get("id")),
            )
    try:
        row = repo.create_invitation(
            str(org_id),
            email,
            role=role,
            invited_by=user_identifier(token),
            project_id=body.project_id,
            ttl_days=DEFAULT_INVITE_TTL_DAYS,
        )
    except (InvalidRoleError, ValueError) as exc:
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "INVALID_ORG_ROLE",
            str(exc),
        ) from exc

    # Deliver (best-effort): no provider key => log-only "would send", and the
    # invite is STILL issued. A transport outage must not roll back the row.
    email_sent = False
    try:
        from services.email_service import get_email_service

        service = await get_email_service()
        result = await service.send_invitation_email(
            to_email=email,
            invitation_url=_invite_accept_url(str(row.get("invite_token", ""))),
            user_name=None,
            inviter_name=token.get("email") or user_identifier(token),
            role=role,
        )
        email_sent = bool(result.success)
    except Exception as exc:  # noqa: BLE001 - mail is advisory, issuance is not
        logger.error("orgs: invitation email failed for %s: %s", email, exc)

    # Invite lifecycle is audited WITHOUT the token, scoped to the org.
    _write_audit(
        repo,
        user_id=user_identifier(token),
        org_id=str(org_id),
        action="org.invite.created",
        resource_type="invitation",
        resource_id=str(row.get("id")),
        details={
            "org_id": org_id,
            "email": email,
            "role": role,
            "email_sent": email_sent,
            "expires_in_days": DEFAULT_INVITE_TTL_DAYS,
        },
        request=request,
    )
    view = _invitation_view(row)
    view["email_sent"] = email_sent
    return view


@orgs_router.delete(
    "/{org_id}/invitations/{invitation_id}",
    dependencies=[Depends(require_ability("org:invite-revoke"))],
)
async def revoke_invitation(
    org_id: str,
    invitation_id: str,
    repo: RepoDep,
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Revoke a pending invitation (admin+); consumed invites are a 409."""
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    try:
        row = repo.get_invitation(str(invitation_id))
    except Exception:  # noqa: BLE001 - unparsable id == no such invite
        row = None
    if row is None or str(row.get("org_id")) != str(org_id):
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "INVITATION_NOT_FOUND",
            f"Invitation {invitation_id} does not exist in this organization.",
        )
    if not repo.revoke_invitation(str(invitation_id)):
        raise _http_error(
            status.HTTP_409_CONFLICT,
            "CONFLICT",
            "INVITATION_NOT_PENDING",
            "Invitation was already accepted or revoked.",
        )
    # Revocations stop a live credential - audited in the org.
    _write_audit(
        repo,
        user_id=user_identifier(token),
        org_id=str(org_id),
        action="org.invite.revoked",
        resource_type="invitation",
        resource_id=str(invitation_id),
        details={"org_id": org_id, "email": row.get("email")},
        request=request,
    )
    return {"revoked": True, "invitation_id": str(invitation_id)}


# ===========================================================================
# Project role overrides
# ===========================================================================


@orgs_router.get("/{org_id}/overrides")
async def list_overrides(
    org_id: str,
    repo: RepoDep,
    token: Annotated[dict[str, Any], Depends(verify_token)],
    project_id: str | None = Query(None, max_length=255),
    limit: int = Query(PAGE_SIZE_DEFAULT, ge=1, le=PAGE_SIZE_MAX),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """Per-project role overrides of this org (admin+), optionally narrowed."""
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    rows = repo.list_org_overrides(str(org_id), project_id=project_id)
    page = _paginate(rows, limit, offset)
    page["items"] = [_override_view(row) for row in page["items"]]
    return page


@orgs_router.put(
    "/{org_id}/overrides/{user_id}/{project_id}",
    dependencies=[Depends(require_ability("member:update"))],
)
async def set_override(
    org_id: str,
    user_id: str,
    project_id: str,
    body: OverrideRoleUpdate,
    repo: RepoDep,
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Grant/replace a per-project role override (admin+).

    The project must hang off the org being managed - an override is never a
    backdoor into another tenant's project.
    """
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    role = _validated_assignable_role(body.role)
    if not repo.project_belongs_to_org(str(project_id), str(org_id)):
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "PROJECT_NOT_IN_ORGANIZATION",
            f"Project {project_id} does not belong to organization {org_id}.",
        )
    row = repo.set_project_override(
        str(user_id), str(project_id), role, granted_by=user_identifier(token)
    )
    # Overrides quietly reshape authZ - audited in the org.
    _write_audit(
        repo,
        user_id=user_identifier(token),
        org_id=str(org_id),
        action="org.override.updated",
        resource_type="project_role_override",
        resource_id=f"{user_id}:{project_id}",
        details={
            "org_id": org_id,
            "user_id": user_id,
            "project_id": project_id,
            "role": role,
        },
        request=request,
    )
    return _override_view(row)


@orgs_router.delete(
    "/{org_id}/overrides/{user_id}/{project_id}",
    dependencies=[Depends(require_ability("member:remove"))],
)
async def delete_override(
    org_id: str,
    user_id: str,
    project_id: str,
    repo: RepoDep,
    request: Request,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Withdraw a per-project override (admin+); absent grants are a 404."""
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    if not repo.remove_project_override(str(user_id), str(project_id)):
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "OVERRIDE_NOT_FOUND",
            f"No override exists for user {user_id} on project {project_id}.",
        )
    # Withdrawing a grant restores base authZ - noted, org-scoped.
    _write_audit(
        repo,
        user_id=user_identifier(token),
        org_id=str(org_id),
        action="org.override.removed",
        resource_type="project_role_override",
        resource_id=f"{user_id}:{project_id}",
        details={"org_id": org_id, "user_id": user_id, "project_id": project_id},
        request=request,
    )
    return {"removed": True, "user_id": user_id, "project_id": project_id}


# ===========================================================================
# SCIM credentials (P5.4 / F8.10) - the admin side of the provisioning pipe
# ===========================================================================
#
# The /scim/v2 endpoints themselves live in routers/scim.py and authenticate
# with the credential issued HERE. Keeping issuance on the JWT-authenticated
# org-admin surface is deliberate: minting a tenant-wide, non-expiring machine
# credential must ride the platform's own authorization (F8.4 ability +
# org-local admin check + audit), not the machine path it unlocks.
#
# The plaintext is returned EXACTLY ONCE and never stored (SHA-256 hash only,
# ``scim.tokens.hash_scim_token``); a lost credential is ROTATED, not recovered.


@orgs_router.get(
    "/{org_id}/scim-token",
    dependencies=[Depends(require_ability("identity:scim-token-manage"))],
)
async def list_scim_tokens(
    org_id: str,
    repo: RepoDep,
    tokens: ScimTokensDep,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Credentials of this org (admin+). Digests never appear - only the hint."""
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    rows = tokens.list_tokens(str(org_id), include_revoked=True)
    return {"items": [token_view(row) for row in rows], "total": len(rows)}


@orgs_router.post(
    "/{org_id}/scim-token",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_ability("identity:scim-token-manage"))],
)
async def issue_scim_token(
    org_id: str,
    body: ScimTokenCreate,
    repo: RepoDep,
    request: Request,
    tokens: ScimTokensDep,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Issue an org-scoped SCIM bearer token for an IdP connector (admin+).

    Paste the returned ``token`` into Okta/Entra ONCE: afterwards only its hash
    exists. Re-issuing under a live name is a 409 - revoke first, so an operator
    can never end up with two indistinguishable live credentials.
    """
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    try:
        row, plaintext = tokens.issue(
            str(org_id), body.name, created_by=user_identifier(token)
        )
    except ScimApiError as exc:
        clash = exc.status_code == status.HTTP_409_CONFLICT
        raise _http_error(
            exc.status_code,
            "CONFLICT" if clash else "BAD_REQUEST",
            "SCIM_TOKEN_NAME_TAKEN" if clash else "INVALID_SCIM_TOKEN",
            exc.detail,
        ) from exc
    # Issuing a credential that can admit/eject members is a security event.
    _write_audit(
        repo,
        user_id=user_identifier(token),
        org_id=str(org_id),
        action="org.scim_token.issued",
        resource_type="scim_token",
        resource_id=str(row.get("id")),
        details={"org_id": org_id, "name": body.name, "token_hint": token_view(row)["token_hint"]},
        request=request,
    )
    view = token_view(row)
    view["token"] = plaintext  # shown once, never persisted, never logged
    view["note"] = (
        "Copy this token now - only its SHA-256 hash is stored. Configure it as "
        "the SCIM bearer credential for /scim/v2."
    )
    return view


@orgs_router.delete(
    "/{org_id}/scim-token/{token_id}",
    dependencies=[Depends(require_ability("identity:scim-token-manage"))],
)
async def revoke_scim_token(
    org_id: str,
    token_id: str,
    repo: RepoDep,
    request: Request,
    tokens: ScimTokensDep,
    token: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Revoke a SCIM credential (admin+). The row survives as evidence."""
    _require_org_role(repo, token, org_id, minimum=CANONICAL_ADMIN)
    if not tokens.revoke(str(org_id), str(token_id)):
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "SCIM_TOKEN_NOT_FOUND",
            f"SCIM token {token_id} does not exist (or is already revoked) in this organization.",
        )
    _write_audit(
        repo,
        user_id=user_identifier(token),
        org_id=str(org_id),
        action="org.scim_token.revoked",
        resource_type="scim_token",
        resource_id=str(token_id),
        details={"org_id": org_id},
        request=request,
    )
    return {"revoked": True, "token_id": str(token_id)}


# ===========================================================================
# Public invite redemption
# ===========================================================================


@invitations_router.post("/{token}/accept")
async def accept_invitation(
    token: str,
    repo: RepoDep,
    request: Request,
    caller: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Redeem an invite token; the caller joins the invitation's org.

    NOT admin-gated and deliberately OUTSIDE ``/api/orgs``: possession of the
    unguessable token plus a valid session IS the credential. The org is bound
    IMPLICITLY by the invitation row (a token can never admit into the wrong
    org), the membership upsert never demotes an existing stronger role, and
    redemption is race-safe inside the repository transaction. Every refusal
    shares ONE envelope (400 ``INVITATION_REJECTED``) distinguished only by
    its ``code`` - uniform on purpose so probing reveals no more than the
    token holder already knows.
    """
    uid = user_identifier(caller)
    try:
        membership = repo.accept_invitation(token, uid, email=caller.get("email"))
    except InviteError as exc:
        raise _http_error(
            status.HTTP_400_BAD_REQUEST,
            "BAD_REQUEST",
            "INVITATION_REJECTED",
            str(exc),
            invitation_code=exc.code,
        ) from exc
    org_id = str(membership.get("org_id", ""))
    org = None
    try:
        org = repo.get_organization(org_id) if org_id else None
    except Exception:  # noqa: BLE001 - enrichment must not sink joining
        org = None
    # The join itself is the tenant-changing event - audited in joined org.
    _write_audit(
        repo,
        user_id=uid,
        org_id=org_id or None,
        action="org.invite.accepted",
        resource_type="organization",
        resource_id=org_id or None,
        details={"org_id": org_id, "role": membership.get("role")},
        request=request,
    )
    return {
        "org_id": org_id,
        "org_name": (org or {}).get("name"),
        "role": membership.get("role"),
        "user_id": uid,
    }


__all__ = ["invitations_router", "orgs_router"]
