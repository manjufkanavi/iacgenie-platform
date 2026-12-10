# SPDX-License-Identifier: MPL-2.0
"""How SCIM resources land in the F8 tenancy model (P5.4 / EVOLUTION-PLAN F8.10).

THE MAPPING, IN ONE TABLE
-------------------------
    SCIM                        platform                                   verdict
    --------------------------------------------------------------------------------
    User (account exists)   ->  org_memberships row                  ADMITTED, active=true
    User (no account yet)   ->  invitations row (pending, F8.5)      HELD,   active=false
    User active=false       ->  membership REMOVED (+ audit row)     DEPARTED
    Group                   ->  scim_groups row (role + roster)      VOCABULARY

Two doctrines govern every method below.

(1) THE PLATFORM NEVER INVENTS ACCOUNTS. A SCIM ``POST /Users`` for an address
    with no ``users`` row does NOT fabricate one - passwords, SSO identity and
    the Keycloak binding are out of scope here. It issues a NORMAL F8.5
    invitation instead (same hash-at-rest token, same expiry, same accept
    ceremony), and reports the principal as ``active: false`` until the person
    actually signs up. Joiner-leaver stays honest: the IdP asks, the human
    answers.

(2) A GROUP CONFERS A ROLE; IT NEVER CREATES ONE. Group rows feed
    ``services.idp_group_mapping.resolve_role_for_groups`` - the F8.7 resolver -
    alongside the installation-wide mappings, so the strongest configured role
    wins and the vocabulary stays in ONE place. ``owner`` is unreachable from
    SCIM (``SCIM_ASSIGNABLE_ROLES`` withholds it): an IdP push must never mint a
    second owner, the same stance ``routers/orgs.py`` takes.

WHY THERE IS NO USER-GROUP JOIN TABLE
-------------------------------------
The IdP owns WHO is in a group; the platform owns WHAT ROLE that group buys.
Persisting a roster twice would guarantee drift, so ``scim_groups.members`` is a
JSON array refreshed wholesale by the connector (last-write-wins) and
``User.groups`` in a response is DERIVED from those rosters - never fabricated.

ISOLATION: EVERY QUERY NAMES THE ORG
------------------------------------
The org id arrives from the verified SCIM credential (:class:`scim.tokens.ScimPrincipal`)
and is threaded into every statement. Neither a path segment nor a body field
can nominate a tenant, so a token from Acme physically cannot read Globex - the
cross-org tests in ``tests/test_scim_api.py`` pin exactly that.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from scim.constants import (
    DEFAULT_PROVISIONED_ROLE,
    DISPLAY_NAME_MAX_LENGTH,
    EXTERNAL_ID_MAX_LENGTH,
    SCIM_ASSIGNABLE_ROLES,
)
from scim.errors import (
    ScimApiError,
    err_invalid_operation,
    err_invalid_value,
    err_not_found,
    err_uniqueness,
)
from scim.filters import FilterNode, matches_filter
from scim.protocol import (
    as_boolean,
    group_resource,
    list_response,
    slice_page,
    user_resource,
)

logger = logging.getLogger(__name__)

USER_LOCATION_BASE = "/scim/v2/Users"
GROUP_LOCATION_BASE = "/scim/v2/Groups"

#: Audit action verbs written through the central F8.8 writer.
AUDIT_USER_CREATED = "scim.user.created"
AUDIT_USER_UPDATED = "scim.user.updated"
AUDIT_USER_DEACTIVATED = "scim.user.deactivated"
AUDIT_USER_HELD = "scim.user.held"
AUDIT_GROUP_CREATED = "scim.group.created"
AUDIT_GROUP_UPDATED = "scim.group.updated"


# ---------------------------------------------------------------------------
# Payload coercion (loose by necessity - SCIM payloads are open-ended)
# ---------------------------------------------------------------------------


def normalize_email(value: Any) -> str:
    """Trimmed + lowered, matching ``repositories.org_repository.normalize_email``."""
    return str(value or "").strip().lower()


def _split_name(full_name: Any) -> tuple[str | None, str | None]:
    """``"Ada Lovelace"`` -> given/family. Display-only convenience."""
    text_value = str(full_name or "").strip()
    if not text_value:
        return None, None
    parts = text_value.split(None, 1)
    given = parts[0] if parts else None
    family = parts[1].strip() if len(parts) > 1 else None
    return given, family


def payload_email(payload: dict[str, Any]) -> str:
    """Address a create/replace payload asserts (``userName`` or first email)."""
    candidate = payload.get("userName")
    if not candidate:
        emails = payload.get("emails")
        if isinstance(emails, list) and emails:
            first = emails[0]
            candidate = first.get("value") if isinstance(first, dict) else first
    email = normalize_email(candidate)
    if not email or "@" not in email:
        raise err_invalid_value(
            "a SCIM user requires a usable 'userName' (or an 'emails' entry) containing '@'."
        )
    return email


def payload_name(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """Given/family from ``name.{given,family}Name`` or a bare ``displayName``."""
    name = payload.get("name")
    if isinstance(name, dict):
        given = name.get("givenName")
        family = name.get("familyName")
        if given or family:
            return (str(given).strip() if given else None,
                    str(family).strip() if family else None)
    display = payload.get("displayName") or payload.get("name")
    if isinstance(display, str):
        return _split_name(display)
    return None, None


def payload_display_name(payload: dict[str, Any]) -> str | None:
    """Full display name reconstructed from the parts we were given."""
    given, family = payload_name(payload)
    parts = [part for part in (given, family) if part]
    return " ".join(parts) if parts else None


def payload_groups(payload: dict[str, Any]) -> list[str]:
    """Group NAMES referenced by ``groups[].display`` (falling back to value)."""
    raw = payload.get("groups")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise err_invalid_value("'groups' must be an array of group references.")
    names: list[str] = []
    for entry in raw:
        if isinstance(entry, dict):
            name = entry.get("display") or entry.get("$ref") or entry.get("value")
        else:
            name = entry
        if name:
            names.append(str(name).rsplit("/", 1)[-1])
    return names


def payload_members(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Normalise ``members[]`` into ``{"value": email, "display": name}`` entries."""
    raw = payload.get("members")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise err_invalid_value("'members' must be an array of member references.")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in raw:
        if isinstance(entry, dict):
            value = entry.get("value") or entry.get("display")
            display = entry.get("display") or value
        else:
            value = display = entry
        email = normalize_email(value)
        if not email or email in seen:
            continue
        seen.add(email)
        out.append({"value": email, "display": str(display or email)})
    return out


def payload_role(payload: dict[str, Any], *, default: str = DEFAULT_PROVISIONED_ROLE) -> str:
    """Explicit ``role`` override, when a client insists on sending one.

    SCIM has no standard role attribute, so this only honours a NON-STANDARD
    ``role`` member some connectors add. Anything outside
    :data:`SCIM_ASSIGNABLE_ROLES` is refused rather than coerced - a silent
    downgrade would look like a successful push that grants nothing.
    """
    raw = payload.get("role")
    if raw is None:
        return default
    role = str(raw).strip().lower()
    if role not in SCIM_ASSIGNABLE_ROLES:
        raise err_invalid_value(
            f"role must be one of {SCIM_ASSIGNABLE_ROLES} - 'owner' cannot be "
            f"assigned through SCIM; got {raw!r}."
        )
    return role


def _bounded(value: Any, limit: int, label: str) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if len(cleaned) > limit:
        raise err_invalid_value(f"{label} exceeds {limit} characters.")
    return cleaned or None


# ---------------------------------------------------------------------------
# Group storage (migration 046's ``scim_groups``)
# ---------------------------------------------------------------------------


class ScimGroupRepository:
    """Thin DAO over ``scim_groups`` - every statement names ``org_id``."""

    def __init__(self, engine: Any = None) -> None:
        self._engine = engine

    @property
    def engine(self) -> Any:
        """Shared pool - injected engines (tests) win, else the org repository."""
        if self._engine is not None:
            return self._engine
        from repositories.org_repository import get_org_repository

        return get_org_repository().engine

    def _query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            result = connection.execute(text(sql), params or {})
            return [dict(row) for row in result.mappings()]

    def _execute(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        with self.engine.begin() as connection:
            result = connection.execute(text(sql), params or {})
            return [dict(row) for row in result.mappings()] if result.returns_rows else []

    def list_groups(self, org_id: str) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT * FROM scim_groups WHERE org_id = :org_id ORDER BY display_name",
            {"org_id": str(org_id)},
        )
        for row in rows:
            row["_members"] = _decode_members(row.get("members"))
        return rows

    def get_group(self, org_id: str, group_id: str) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT * FROM scim_groups WHERE id = :id AND org_id = :org_id",
            {"id": str(group_id), "org_id": str(org_id)},
        )
        if not rows:
            return None
        row = rows[0]
        row["_members"] = _decode_members(row.get("members"))
        return row

    def find_by_name(self, org_id: str, display_name: str) -> dict[str, Any] | None:
        """Case-insensitive lookup (mirrors the F8.7 resolver's tolerance)."""
        needle = str(display_name or "").strip().casefold()
        for row in self.list_groups(org_id):
            if str(row.get("display_name", "")).strip().casefold() == needle:
                return row
        return None

    def save(
        self,
        org_id: str,
        *,
        display_name: str,
        role: str,
        members: list[dict[str, str]],
        external_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert-or-replace by (org, display name); returns the stored row."""
        existing = self.find_by_name(org_id, display_name)
        params: dict[str, Any] = {
            "org_id": str(org_id),
            "display_name": display_name,
            "role": role,
            "members": json.dumps(members),
            "external_id": external_id,
        }
        if existing is not None:
            rows = self._execute(
                """
                UPDATE scim_groups
                SET role = :role, members = :members, external_id = :external_id,
                    updated_at = NOW()
                WHERE id = :id
                RETURNING *
                """,
                {**params, "id": str(existing["id"])},
            )
        else:
            rows = self._execute(
                """
                INSERT INTO scim_groups
                    (org_id, display_name, role, members, external_id)
                VALUES (:org_id, :display_name, :role, :members, :external_id)
                RETURNING *
                """,
                params,
            )
        row = rows[0] if rows else {}
        row["_members"] = _decode_members(row.get("members"))
        return row


def _decode_members(raw: Any) -> list[dict[str, str]]:
    """JSON roster -> list of member refs (tolerant of a legacy/plain string)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, dict):
            value = str(entry.get("value") or entry.get("display") or "")
            if value:
                out.append({"value": value, "display": str(entry.get("display") or value)})
        elif entry:
            out.append({"value": str(entry), "display": str(entry)})
    return out


# ---------------------------------------------------------------------------
# Principals - the union of admitted members and held (invited) addresses
# ---------------------------------------------------------------------------


@dataclass
class Principal:
    """One SCIM user view, however it arrived (member row or pending invite)."""

    scim_id: str
    email: str
    role: str
    active: bool
    given_name: str | None = None
    family_name: str | None = None
    created_at: Any = None
    modified_at: Any = None
    invitation_id: str | None = None
    user_id: str | None = None

    @property
    def display_name(self) -> str | None:
        parts = [part for part in (self.given_name, self.family_name) if part]
        return " ".join(parts) if parts else None

    @property
    def held(self) -> bool:
        """True while the person has no account yet (invitation outstanding)."""
        return self.invitation_id is not None


def _principal_from_membership(row: dict[str, Any]) -> Principal:
    given, family = _split_name(row.get("user_name"))
    return Principal(
        scim_id=str(row.get("user_id")),
        email=normalize_email(row.get("user_email")),
        role=str(row.get("role") or DEFAULT_PROVISIONED_ROLE),
        active=True,
        given_name=given,
        family_name=family,
        created_at=row.get("created_at"),
        modified_at=row.get("created_at"),
        user_id=str(row.get("user_id")),
    )


def _principal_from_invitation(row: dict[str, Any]) -> Principal:
    given, family = _split_name(row.get("invited_by"))
    return Principal(
        scim_id=str(row.get("id")),
        email=normalize_email(row.get("email")),
        role=str(row.get("role") or DEFAULT_PROVISIONED_ROLE),
        active=False,
        given_name=given,
        family_name=family,
        created_at=row.get("created_at"),
        modified_at=row.get("created_at"),
        invitation_id=str(row.get("id")),
    )


def _sort_key(principal: Principal) -> tuple[str, str]:
    from scim.protocol import to_iso

    return (to_iso(principal.created_at) or "", principal.email)


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


class ScimProvisioningService:
    """Translates SCIM CRUD into org tenancy mutations (and back).

    Constructor arguments are all injectable: tests hand in fakes, production
    lets the singletons resolve lazily. Nothing here touches HTTP.
    """

    def __init__(
        self,
        *,
        org_repo: Any = None,
        group_repo: Any = None,
        mapping_repo: Any = None,
        notify: NotifyHook | None = None,
    ) -> None:
        self._org_repo = org_repo
        self._group_repo = group_repo
        self._mapping_repo = mapping_repo
        # Injectable so a test observes the invite mail without spawning threads
        # (and so an ee/ extractor can plug its own transport).
        self._notify: NotifyHook = notify if notify is not None else _spawn_email_delivery

    # -- collaborators (lazy singletons) ------------------------------------

    @property
    def org_repo(self) -> Any:
        if self._org_repo is None:
            from repositories.org_repository import get_org_repository

            self._org_repo = get_org_repository()
        return self._org_repo

    @property
    def group_repo(self) -> Any:
        if self._group_repo is None:
            self._group_repo = ScimGroupRepository()
        return self._group_repo

    @property
    def mapping_repo(self) -> Any:
        if self._mapping_repo is None:
            from services.idp_group_mapping import IdpGroupMappingRepository

            self._mapping_repo = IdpGroupMappingRepository()
        return self._mapping_repo

    # ======================================================================
    # USERS - reads
    # ======================================================================

    def list_principals(self, org_id: str) -> list[Principal]:
        """Everyone the token's org can see: admitted members FIRST-class, held
        invitations alongside them (sorted stably so paging never skips)."""
        repo = self.org_repo
        principals: list[Principal] = []
        for row in repo.list_members(str(org_id)):
            principals.append(_principal_from_membership(row))
        for row in repo.list_invitations(str(org_id), include_consumed=False):
            principals.append(_principal_from_invitation(row))
        principals.sort(key=_sort_key)
        return principals

    def resolve_principal(self, org_id: str, identifier: str) -> Principal | None:
        """Find one principal by SCIM id INSIDE ``org_id`` (never cross-org)."""
        wanted = str(identifier or "")
        for principal in self.list_principals(org_id):
            if principal.scim_id == wanted:
                return principal
        # Last resort: an id that is neither a membership uid nor a pending
        # invitation id may still name the PERSON (some connectors key on the
        # address). Matched inside the org only.
        needle = normalize_email(wanted)
        if "@" in needle:
            for principal in self.list_principals(org_id):
                if principal.email == needle:
                    return principal
        return None

    def groups_for(
        self,
        org_id: str,
        email: str,
        *,
        group_rows: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, str]]:
        """Group references whose SYNCED roster contains ``email`` (derived,
        never invented - see module docstring).

        ``group_rows`` lets a BATCH caller (a listing) read the roster ONCE
        instead of per principal - an IdP syncing five thousand users must not
        trigger five thousand group queries.
        """
        wanted = normalize_email(email)
        refs: list[dict[str, str]] = []
        rows = (
            group_rows
            if group_rows is not None
            else self.group_repo.list_groups(org_id)
        )
        for row in rows:
            for member in row.get("_members") or []:
                if normalize_email(member.get("value")) == wanted:
                    refs.append(
                        {
                            "value": str(row.get("id")),
                            "display": str(row.get("display_name")),
                            "$ref": f"{GROUP_LOCATION_BASE}/{row.get('id')}",
                        }
                    )
                    break
        return refs

    def render_user(
        self,
        org_id: str,
        principal: Principal,
        *,
        role: str | None = None,
        group_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Project a principal onto the wire (adds derived group refs)."""
        return user_resource(
            resource_id=principal.scim_id,
            user_name=principal.email,
            given_name=principal.given_name,
            family_name=principal.family_name,
            active=principal.active,
            groups=self.groups_for(org_id, principal.email, group_rows=group_rows),
            created=principal.created_at,
            modified=principal.modified_at,
            location_base=USER_LOCATION_BASE,
            role=role or principal.role,
        )

    def list_users(
        self,
        org_id: str,
        *,
        start_index: int,
        page_size: int,
        filter_node: FilterNode | None = None,
    ) -> dict[str, Any]:
        group_rows = self.group_repo.list_groups(str(org_id))  # ONE read per listing
        matched = [
            self.render_user(org_id, principal, group_rows=group_rows)
            for principal in self.list_principals(org_id)
            if matches_filter(
                filter_node, self._filter_record(org_id, principal, group_rows), "User"
            )
        ]
        return list_response(
            slice_page(matched, start_index, page_size),
            total_results=len(matched),
            start_index=start_index,
            items_per_page=page_size,
        )

    def _filter_record(
        self, org_id: str, principal: Principal, group_rows: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """The wire shape MINUS ``meta`` - filters never branch on presentation."""
        rendered = self.render_user(org_id, principal, group_rows=group_rows)
        rendered.pop("meta", None)
        return rendered

    def get_user(self, org_id: str, identifier: str) -> dict[str, Any]:
        principal = self.resolve_principal(org_id, identifier)
        if principal is None:
            raise err_not_found("User", identifier)
        return self.render_user(org_id, principal)

    # ======================================================================
    # USERS - writes
    # ======================================================================

    def create_user(self, org_id: str, payload: dict[str, Any], *, actor: str,
                    ip: str | None = None, ua: str | None = None) -> dict[str, Any]:
        """``POST /Users`` - admit an existing account, or HOLD a new address."""
        email = payload_email(payload)
        role = self.role_for_groups(org_id, payload_groups(payload))
        role = _requested_role(payload, role)
        given, family = payload_name(payload)

        existing_user = self._find_account(email)
        if existing_user is not None:
            uid = str(existing_user.get("id"))
            if self.org_repo.get_membership(str(org_id), uid) is not None:
                raise err_uniqueness(
                    f"A user with userName {email!r} already exists in this organization."
                )
            membership = self.org_repo.upsert_member(str(org_id), uid, role)
            self._profile_update(existing_user, given, family)
            principal = Principal(
                scim_id=uid,
                email=email,
                role=str(membership.get("role") or role),
                active=True,
                given_name=given,
                family_name=family,
                created_at=membership.get("created_at"),
                modified_at=datetime.now(UTC),
                user_id=uid,
            )
            self._audit(
                org_id,
                actor=actor,
                action=AUDIT_USER_CREATED,
                resource_id=uid,
                details={"email": email, "role": role, "held": False},
                ip=ip,
                ua=ua,
            )
            return self.render_user(org_id, principal)

        # No account: F8.5 semantics - a pending, single-use invitation.
        invitation = self._hold(org_id, email, role, actor=actor)
        principal = _principal_from_invitation(invitation)
        principal.given_name, principal.family_name = given, family
        self._audit(
            org_id,
            actor=actor,
            action=AUDIT_USER_HELD,
            resource_id=principal.scim_id,
            details={"email": email, "role": role, "held": True},
            ip=ip,
            ua=ua,
        )
        return self.render_user(org_id, principal)

    def replace_user(
        self, org_id: str, identifier: str, payload: dict[str, Any], *, actor: str,
        ip: str | None = None, ua: str | None = None,
    ) -> dict[str, Any]:
        """``PUT /Users/{id}`` - full replacement of the mutable attributes."""
        principal = self._require_principal(org_id, identifier)
        email = payload_email(payload)
        if email != principal.email:
            raise err_invalid_operation(
                "userName is immutable: SCIM cannot rename or merge platform accounts. "
                "Deactivate this user and create a new one instead."
            )

        if not as_boolean(payload.get("active"), default=True):
            return self.deactivate(org_id, principal, actor=actor, ip=ip, ua=ua)

        given, family = payload_name(payload)
        role = _requested_role(payload, self.role_for_groups(org_id, payload_groups(payload)))
        self._apply_role(org_id, principal, role, actor=actor, ip=ip, ua=ua)
        self._apply_profile(principal, given, family)
        principal.role = role
        principal.given_name, principal.family_name = given or principal.given_name, (
            family or principal.family_name
        )
        principal.modified_at = datetime.now(UTC)
        self._audit(
            org_id,
            actor=actor,
            action=AUDIT_USER_UPDATED,
            resource_id=principal.scim_id,
            details={"email": principal.email, "role": role, "held": principal.held},
            ip=ip,
            ua=ua,
        )
        return self.render_user(org_id, principal)

    def patch_user(
        self, org_id: str, identifier: str, operations: list[dict[str, Any]], *, actor: str,
        ip: str | None = None, ua: str | None = None,
    ) -> dict[str, Any]:
        """``PATCH /Users/{id}`` - RFC 7643 §3.5.1 Operations.

        Honoured paths: ``active`` (the joiner-leaver switch), ``groups``
        (role re-resolution) and ``name`` / ``name.givenName`` /
        ``name.familyName`` (display profile). Anything else is refused with
        ``invalidOperation`` rather than silently ignored - a connector told
        "ok" about a change that never landed is worse than one told "no".
        """
        if not isinstance(operations, list) or not operations:
            raise err_invalid_operation("a PATCH requires a non-empty 'Operations' array.")
        principal = self._require_principal(org_id, identifier)
        changed = False
        for operation in operations:
            if not isinstance(operation, dict):
                raise err_invalid_operation("each Operation must be an object.")
            op = str(operation.get("op") or "").strip().lower()
            path = str(operation.get("path") or "").strip()
            if op not in ("add", "replace"):
                raise err_invalid_operation(
                    f"unsupported operation {operation.get('op')!r} - SCIM PATCH on this "
                    f"surface implements 'add' and 'replace' only."
                )
            normalised = path.casefold()
            if normalised == "active":
                self._set_active(
                    org_id,
                    principal,
                    active=as_boolean(operation.get("value")),
                    actor=actor,
                    ip=ip,
                    ua=ua,
                )
                changed = True
            elif normalised == "groups":
                role = self.role_for_groups(org_id, _group_names_from_value(operation.get("value")))
                self._apply_role(org_id, principal, role, actor=actor, ip=ip, ua=ua)
                principal.role = role
                changed = True
            elif normalised in ("name", "name.givenname", "name.familyname"):
                given, family = _name_patch(path, operation.get("value"))
                # MERGE, never clobber: patching the given name must not erase
                # the surname the directory already holds.
                given = given if given is not None else principal.given_name
                family = family if family is not None else principal.family_name
                self._apply_profile(principal, given, family)
                principal.given_name, principal.family_name = given, family
                changed = True
            else:
                raise err_invalid_operation(
                    f"path {path!r} cannot be modified over SCIM on this surface "
                    f"(mutable paths: active, groups, name, name.givenName, name.familyName)."
                )
        principal.modified_at = datetime.now(UTC)
        if changed:
            self._audit(
                org_id,
                actor=actor,
                action=AUDIT_USER_UPDATED,
                resource_id=principal.scim_id,
                details={
                    "email": principal.email,
                    "role": principal.role,
                    "held": principal.held,
                    "operations": [str(o.get("path")) for o in operations if isinstance(o, dict)],
                },
                ip=ip,
                ua=ua,
            )
        refreshed = self.resolve_principal(org_id, principal.scim_id)
        return self.render_user(org_id, refreshed or principal)

    def deactivate(
        self, org_id: str, principal: Principal, *, actor: str,
        ip: str | None = None, ua: str | None = None,
    ) -> dict[str, Any]:
        """Leaver path: drop the membership (or withdraw the hold) + audit row.

        Refuses to strand an organisation: deactivating the LAST owner is a 403
        ``invalidAuthZ``, mirroring ``routers/orgs.py``'s ``LAST_OWNER_PROTECTED``
        guard - an IdP glitch must not lock everybody out of an tenant.
        """
        if principal.role == "owner" and principal.active and self._is_sole_owner(org_id):
            raise ScimApiError(
                403,
                "invalidAuthZ",
                "The last owner of an organization cannot be deactivated over SCIM - "
                "transfer ownership first.",
            )
        removed = False
        if principal.user_id is not None:
            removed = bool(self.org_repo.remove_member(str(org_id), principal.user_id))
        elif principal.invitation_id is not None:
            removed = bool(self.org_repo.revoke_invitation(principal.invitation_id))
        principal.active = False
        self._audit(
            org_id,
            actor=actor,
            action=AUDIT_USER_DEACTIVATED,
            resource_id=principal.scim_id,
            details={
                "email": principal.email,
                "role": principal.role,
                "membership_removed": removed,
                "held": principal.held,
            },
            ip=ip,
            ua=ua,
        )
        return self.render_user(org_id, principal)

    # ======================================================================
    # GROUPS
    # ======================================================================

    def render_group(self, row: dict[str, Any]) -> dict[str, Any]:
        return group_resource(
            resource_id=str(row.get("id")),
            display_name=str(row.get("display_name") or ""),
            members=row.get("_members") or [],
            external_id=row.get("external_id"),
            created=row.get("created_at"),
            modified=row.get("updated_at") or row.get("created_at"),
            location_base=GROUP_LOCATION_BASE,
            role=row.get("role"),
        )

    def list_groups(
        self,
        org_id: str,
        *,
        start_index: int,
        page_size: int,
        filter_node: FilterNode | None = None,
    ) -> dict[str, Any]:
        rendered = [
            self.render_group(row)
            for row in self.group_repo.list_groups(str(org_id))
            if matches_filter(filter_node, self.render_group(row), "Group")
        ]
        return list_response(
            slice_page(rendered, start_index, page_size),
            total_results=len(rendered),
            start_index=start_index,
            items_per_page=page_size,
        )

    def get_group(self, org_id: str, identifier: str) -> dict[str, Any]:
        row = self.group_repo.get_group(str(org_id), identifier)
        if row is None:
            raise err_not_found("Group", identifier)
        return self.render_group(row)

    def create_group(
        self, org_id: str, payload: dict[str, Any], *, actor: str,
        ip: str | None = None, ua: str | None = None,
    ) -> dict[str, Any]:
        display_name = _bounded(
            payload.get("displayName"), DISPLAY_NAME_MAX_LENGTH, "displayName"
        )
        if not display_name:
            raise err_invalid_value("a SCIM group requires a 'displayName'.")
        if self.group_repo.find_by_name(str(org_id), display_name) is not None:
            raise err_uniqueness(
                f"A group named {display_name!r} already exists in this organization."
            )
        role = payload_role(payload)
        members = payload_members(payload)
        external_id = _bounded(
            payload.get("externalId"), EXTERNAL_ID_MAX_LENGTH, "externalId"
        )
        row = self.group_repo.save(
            str(org_id),
            display_name=display_name,
            role=role,
            members=members,
            external_id=external_id,
        )
        self._audit(
            org_id,
            actor=actor,
            action=AUDIT_GROUP_CREATED,
            resource_id=str(row.get("id")),
            resource_type="scim_group",
            details={"display_name": display_name, "role": role, "members": len(members)},
            ip=ip,
            ua=ua,
        )
        return self.render_group(row)

    def replace_group(
        self, org_id: str, identifier: str, payload: dict[str, Any], *, actor: str,
        ip: str | None = None, ua: str | None = None,
    ) -> dict[str, Any]:
        """``PUT /Groups/{id}`` - replace name/role/roster (the IdP's snapshot)."""
        current = self.group_repo.get_group(str(org_id), identifier)
        if current is None:
            raise err_not_found("Group", identifier)
        display_name = _bounded(
            payload.get("displayName"),
            DISPLAY_NAME_MAX_LENGTH,
            "displayName",
        ) or str(current.get("display_name"))
        clash = self.group_repo.find_by_name(str(org_id), display_name)
        if clash is not None and str(clash.get("id")) != str(current.get("id")):
            raise err_uniqueness(
                f"A group named {display_name!r} already exists in this organization."
            )
        role = payload_role(payload, default=str(current.get("role") or DEFAULT_PROVISIONED_ROLE))
        members = (
            payload_members(payload)
            if payload.get("members") is not None
            else list(current.get("_members") or [])
        )
        external_id = (
            _bounded(payload.get("externalId"), EXTERNAL_ID_MAX_LENGTH, "externalId")
            if "externalId" in payload
            else current.get("external_id")
        )
        row = self.group_repo.save(
            str(org_id),
            display_name=display_name,
            role=role,
            members=members,
            external_id=external_id,
        )
        self._audit(
            org_id,
            actor=actor,
            action=AUDIT_GROUP_UPDATED,
            resource_id=str(row.get("id")),
            resource_type="scim_group",
            details={
                "display_name": display_name,
                "role": role,
                "members": len(members),
                "previous_role": current.get("role"),
            },
            ip=ip,
            ua=ua,
        )
        return self.render_group(row)

    # ======================================================================
    # Internals
    # ======================================================================

    def role_for_groups(self, org_id: str, group_names: list[str]) -> str:
        """Strongest configured role among ``group_names`` (F8.7 resolver).

        Candidates are the org's SCIM groups PLUS the installation-wide
        ``idp_group_mappings``; both are SUGGESTIONS consumed by
        :func:`services.idp_group_mapping.resolve_role_for_groups`, which ranks
        them deterministically. No match => ``member``.
        """
        if not group_names:
            return DEFAULT_PROVISIONED_ROLE
        candidates: list[dict[str, Any]] = [
            {
                "idp_group": row.get("display_name"),
                "role": row.get("role"),
                "enabled": True,
            }
            for row in self.group_repo.list_groups(str(org_id))
        ]
        try:
            from services.idp_group_mapping import load_active_mappings

            candidates.extend(load_active_mappings() or [])
        except Exception as exc:  # noqa: BLE001 - a broken mapping table must not break SCIM
            logger.debug("scim: installation mappings unavailable (%s)", exc)
        try:
            from services.idp_group_mapping import resolve_role_for_groups

            resolved = resolve_role_for_groups(group_names, candidates)
        except Exception as exc:  # noqa: BLE001 - degrade to the default role
            logger.debug("scim: role resolution failed (%s)", exc)
            return DEFAULT_PROVISIONED_ROLE
        if resolved is None:
            return DEFAULT_PROVISIONED_ROLE
        role = str(resolved.role)
        return role if role in SCIM_ASSIGNABLE_ROLES else DEFAULT_PROVISIONED_ROLE

    def _require_principal(self, org_id: str, identifier: str) -> Principal:
        principal = self.resolve_principal(org_id, identifier)
        if principal is None:
            raise err_not_found("User", identifier)
        return principal

    def _find_account(self, email: str) -> dict[str, Any] | None:
        finder = getattr(self.org_repo, "find_user_by_email", None)
        if finder is None:  # a fake repository predating the SCIM helper
            return None
        try:
            return finder(email)
        except Exception as exc:  # noqa: BLE001 - directory outage => treat as unknown
            logger.warning("scim: user lookup for %s failed: %s", email, exc)
            return None

    def _hold(self, org_id: str, email: str, role: str, *, actor: str) -> dict[str, Any]:
        """Issue (or refresh) the F8.5 pending invitation for an unknown address."""
        invitation = self.org_repo.create_invitation(
            str(org_id),
            email,
            role=role,
            invited_by=actor,
            project_id=None,
        )
        self._deliver_hold(email, str(invitation.get("invite_token") or ""))
        return invitation

    def _deliver_hold(self, email: str, plaintext_token: str) -> None:
        """Hand a freshly issued invite to the notification hook (best effort).

        The accept-link shape is borrowed from ``routers/orgs.py`` ON PURPOSE:
        one builder, so a future change to the dashboard route cannot leave SCIM
        issuing links to a retired path. Imported lazily because that module
        imports this package's siblings at module scope.
        """
        if not plaintext_token:
            return
        try:
            from routers.orgs import _invite_accept_url

            accept_url = _invite_accept_url(plaintext_token)
        except Exception as exc:  # noqa: BLE001 - link shape is cosmetic here
            logger.debug("scim: could not build the accept link (%s)", exc)
            return
        try:
            self._notify(email, accept_url, None)
        except Exception as exc:  # noqa: BLE001 - mail is advisory, the hold is not
            logger.warning("scim: invitation notification for %s failed: %s", email, exc)

    def _apply_role(
        self, org_id: str, principal: Principal, role: str, *, actor: str,
        ip: str | None = None, ua: str | None = None,
    ) -> None:
        """Land ``role`` on whichever representation the principal has."""
        if principal.user_id is not None:
            self.org_repo.upsert_member(str(org_id), principal.user_id, role)
            return
        if principal.invitation_id is not None:
            # Held: refresh the pending invitation so the role it will grant is
            # the current one (repository UPSERTs onto the pending row).
            self.org_repo.create_invitation(
                str(org_id), principal.email, role=role, invited_by=actor
            )

    def _apply_profile(self, principal: Principal, given: str | None, family: str | None) -> None:
        if principal.user_id is None:
            return  # a held address has no profile row to write yet
        display = " ".join(part for part in (given, family) if part)
        if not display:
            return
        updater = getattr(self.org_repo, "rename_user", None)
        if updater is None:
            return
        try:
            updater(principal.user_id, display)
        except Exception as exc:  # noqa: BLE001 - cosmetics must not fail a push
            logger.debug("scim: profile update for %s failed: %s", principal.user_id, exc)

    def _profile_update(
        self, account: dict[str, Any], given: str | None, family: str | None
    ) -> None:
        display = " ".join(part for part in (given, family) if part)
        if not display:
            return
        updater = getattr(self.org_repo, "rename_user", None)
        if updater is None:
            return
        try:
            updater(str(account.get("id")), display)
        except Exception as exc:  # noqa: BLE001
            logger.debug("scim: profile update failed: %s", exc)

    def _set_active(
        self, org_id: str, principal: Principal, *, active: bool, actor: str,
        ip: str | None = None, ua: str | None = None,
    ) -> None:
        if not active:
            self.deactivate(org_id, principal, actor=actor, ip=ip, ua=ua)
            return
        if principal.user_id is not None:
            self.org_repo.upsert_member(str(org_id), principal.user_id, principal.role)
            return
        # Reactivating a held address: the account still does not exist, so the
        # hold simply stands (the invitation remains outstanding).
        principal.active = False

    def _is_sole_owner(self, org_id: str) -> bool:
        owners = [
            member
            for member in self.org_repo.list_members(str(org_id))
            if str(member.get("role", "")).lower() == "owner"
        ]
        return len(owners) <= 1

    def _audit(
        self,
        org_id: str,
        *,
        actor: str,
        action: str,
        resource_id: str,
        details: dict[str, Any],
        resource_type: str = "scim_principal",
        ip: str | None = None,
        ua: str | None = None,
    ) -> None:
        """Central F8.8 audit writer; NEVER raises (its contract).

        ``resource_type`` distinguishes a PERSON from a GROUP in the trail - an
        access review asking "which groups did this IdP create?" must not have to
        infer it from the action verb.
        """
        from services.audit import log_admin_action

        log_admin_action(
            actor,
            str(org_id),
            action,
            resource_type,
            str(resource_id),
            {**details, "org_id": str(org_id)},
            ip=ip,
            ua=ua,
            engine=getattr(self.org_repo, "engine", None),
        )


#: Signature of the injected notification hook: ``(email, accept_url, role)``.
NotifyHook = Callable[[str, str, str | None], None]


def _run_coroutine(coroutine: Any) -> None:
    """Drain a coroutine to completion on a PRIVATE event loop (worker thread)."""
    try:
        asyncio.run(coroutine)
    except Exception as exc:  # noqa: BLE001 - a dead mailbox must not surface
        logger.warning("scim: invitation mail failed: %s", exc)


def _spawn_email_delivery(email: str, accept_url: str, role: str | None) -> None:
    """Default hook: deliver the invite mail OFF the request path.

    Provisioning answers the connector immediately; SMTP latency (or an outage)
    belongs in a daemon thread, never in the joiner's HTTP response. Failure is
    logged, never propagated - the invitation row already exists.
    """

    async def _send() -> None:
        from services.email_service import get_email_service

        service = await get_email_service()
        await service.send_invitation_email(
            to_email=email,
            invitation_url=accept_url,
            user_name=None,
            inviter_name="SCIM provisioning",
            role=role or DEFAULT_PROVISIONED_ROLE,
        )

    thread = threading.Thread(
        target=_run_coroutine,
        args=(_send(),),
        name="scim-invite-mail",
        daemon=True,
    )
    thread.start()


# ---------------------------------------------------------------------------
# Small payload helpers shared by create/replace/patch
# ---------------------------------------------------------------------------


def _requested_role(payload: dict[str, Any], derived: str) -> str:
    """Honour a non-standard ``role`` member, else keep the derived role."""
    if payload.get("role") is None:
        return derived
    return payload_role(payload)


def _group_names_from_value(value: Any) -> list[str]:
    """Names from a PATCH ``groups`` operand (array of refs or a lone string)."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.rsplit("/", 1)[-1]]
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise err_invalid_value("'groups' must be an array of group references.")
    names: list[str] = []
    for entry in value:
        if isinstance(entry, dict):
            name = entry.get("display") or entry.get("$ref") or entry.get("value")
        else:
            name = entry
        if name:
            names.append(str(name).rsplit("/", 1)[-1])
    return names


def _name_patch(path: str, value: Any) -> tuple[str | None, str | None]:
    """Interpret a ``name``-shaped PATCH operand."""
    normalised = path.casefold()
    if isinstance(value, str):
        if normalised == "name.givenname":
            return value.strip() or None, None
        if normalised == "name.familyname":
            return None, value.strip() or None
        given, family = _split_name(value)
        return given, family
    if isinstance(value, dict):
        given = value.get("givenName")
        family = value.get("familyName")
        if given or family:
            return (
                str(given).strip() if given else None,
                str(family).strip() if family else None,
            )
        given, family = _split_name(value.get("formatted"))
        return given, family
    if value is None:
        return None, None
    raise err_invalid_value("'name' operands must be strings or objects.")
