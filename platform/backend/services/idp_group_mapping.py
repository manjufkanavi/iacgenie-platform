# SPDX-License-Identifier: MPL-2.0
"""Admin-configurable IdP group -> canonical role mapping (EVOLUTION-PLAN §F8.7).

WHAT THIS MODULE IS
-------------------
The narrow, ADMINISTRATOR-EDITABLE bridge between the identity provider and the
platform's role vocabulary: a row saying "the Keycloak group ``platform-leads``
means ``admin`` here". Rows live in the APP DATABASE (migration
``045_idp_group_mappings``) so an operator retunes them from the dashboard
(Settings -> SSO) instead of performing a Keycloak ceremony, and the table ships
EMPTY - an install that never configures a mapping behaves exactly as it did
before F8.7.

THE AUTHORIZATION TRUTH RULE (non-negotiable)
---------------------------------------------
A mapped group is a SUGGESTION, never a GRANT::

    project_role_overrides.role      <- per-project grant   (DECISION, wins)
    org_memberships.role             <- org membership      (DECISION, wins)
    token role claims                <- what the IdP asserted
    idp_group_mappings.role          <- F8.7 SUGGESTION     (lowest, gap-fill)

Membership and overrides are owned by :mod:`services.permissions`
(``resolve_effective_role``) and are never consulted by this module: it answers
one question - "what role does this TOKEN hint at?" - and its callers decide
whether to listen. ``middleware.jwt_validator._extract_role`` slots the answer
in BEHIND every explicit role claim, so a token that asserts a role keeps that
role and the mapping only replaces the blanket ``member`` default.

TWO ROLE VOCABULARIES, ONE DIRECTION BETWEEN THEM
-------------------------------------------------
Rows STORE the canonical vocabulary (``owner`` / ``admin`` / ``member`` /
``viewer`` - the same closed set as ``org_memberships``). Anything that puts a
suggestion where a TOKEN CLAIM lives must translate it first through
:meth:`MappedRole.backend_role`, because ``admin`` means organisational admin
here and LEGACY platform admin in a token (see that property - getting this
wrong silently promotes the bearer to operator).

CLAIM NAME VARIANCE (read this before filing "it does not work")
----------------------------------------------------------------
There is no single standard claim for group membership. Out of the box this
module consults, IN ORDER::

    realm_groups   - the spelling several Keycloak deployments adopt via a
                     group protocol mapper (and the one §F8.7 names)
    groups         - stock Keycloak "Group Membership" mapper output

Either may be replaced by setting ``IDP_GROUP_CLAIMS`` (comma-separated; dotted
paths such as ``realm_access.groups`` are supported for realms that nest the
values). ``realm_roles`` and friends are ordinary claim NAMES too - point the
variable at whatever the realm actually emits rather than widening the defaults
silently. Values may be a list or a comma-separated string; Keycloak group
PATHS (``/iacgenie/platform-leads``) match on either the full path or its leaf.

FAILURES ARE QUIET BY DESIGN
----------------------------
Every database interaction is best-effort: an unmigrated install, a SQLite test
run or a dead pool yields "no suggestion" (and a cooldown so a broken schema is
not queried per request), never a 500 on the login path. ``IDP_GROUP_MAPPING_ENABLED``
turns the whole subsystem off without a redeploy of code.

WHAT THIS MODULE DOES NOT DO
----------------------------
No SCIM (deferred to Phase 5), no SAML attribute handling, no automatic org
JOIN - admitting somebody into an organisation stays an invitation or an admin
decision (F8.5/F8.9). Pure functions first, DB second, so tests exercise the
matching rules without a database.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Vocabulary + configuration
# ---------------------------------------------------------------------------

#: Roles an administrator may map an IdP group onto. Byte-identical to the CHECK
#: in migrations 041/045 and to ``repositories.org_repository.ORG_ROLES``; kept
#: local so this module stays import-light (it is loaded on the token path).
MAPPABLE_ROLES: tuple[str, ...] = ("owner", "admin", "member", "viewer")

#: Most privileged first - the ladder :func:`resolve_role_for_groups` ranks by.
ROLE_PRECEDENCE: Mapping[str, int] = {role: idx for idx, role in enumerate(MAPPABLE_ROLES)}

#: Kill switch. Truthy-negative values disable the subsystem entirely.
ENABLED_ENV_VAR = "IDP_GROUP_MAPPING_ENABLED"
#: Spellings of ``IDP_GROUP_MAPPING_ENABLED`` that switch the subsystem OFF.
DISABLED_WORD_SPELLINGS = frozenset({"0", "false", "no", "off"})

#: Claim names consulted for group membership (comma-separated override).
CLAIM_ENV_VAR = "IDP_GROUP_CLAIMS"
DEFAULT_GROUP_CLAIMS: tuple[str, ...] = ("realm_groups", "groups")

#: Bounds mirrored by the 045 column widths - validated here so a typo is a
#: 422 in the admin API instead of a truncated/failed INSERT deeper down.
GROUP_NAME_MAX_LENGTH = 255
NOTE_MAX_LENGTH = 500

#: How long a mapping snapshot is reused. The resolver runs on the TOKEN path;
#: a per-request query against a handful of admin-authored rows is waste, and a
#: changed mapping becoming visible within a minute is plenty.
CACHE_TTL_SECONDS = 60.0

#: Cooldown after the mapping layer proves unusable (missing table, dead pool).
_UNAVAILABLE_COOLDOWN_SECONDS = 60.0
_unavailable_until = 0.0
_cache: tuple[float, tuple[dict[str, Any], ...]] | None = None
_cache_lock = threading.Lock()


class IdpGroupMappingError(Exception):
    """Base error for mapping administration."""


class InvalidMappingRoleError(IdpGroupMappingError):
    """Raised when a role outside :data:`MAPPABLE_ROLES` is supplied."""


class InvalidGroupNameError(IdpGroupMappingError):
    """Raised when an IdP group name is blank or longer than the column."""


# ---------------------------------------------------------------------------
# Configuration readers
# ---------------------------------------------------------------------------


def mapping_enabled() -> bool:
    """Whether the subsystem is armed (``IDP_GROUP_MAPPING_ENABLED``)."""
    raw = os.getenv(ENABLED_ENV_VAR, "").strip().lower()
    return raw not in DISABLED_WORD_SPELLINGS


def configured_group_claims() -> tuple[str, ...]:
    """Claim names consulted for group membership, in priority order.

    ``IDP_GROUP_CLAIMS`` replaces the defaults wholesale (an operator whose
    realm emits ``realm_roles`` or a bespoke claim points it there); unset or
    blank falls back to :data:`DEFAULT_GROUP_CLAIMS`.
    """
    raw = os.getenv(CLAIM_ENV_VAR, "")
    names = tuple(part.strip() for part in raw.split(",") if part.strip())
    return names or DEFAULT_GROUP_CLAIMS


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable without a database)
# ---------------------------------------------------------------------------


def normalize_group_name(raw: Any) -> str:
    """Stored/comparison form of a group name: trimmed, interior spacing kept.

    Case is PRESERVED for display and folded only at match time, so an operator
    can read back the spelling their realm actually uses.
    """
    return " ".join(str(raw or "").split()).strip()


def _flatten(values: Any) -> Iterator[str]:
    """Strings inside a claim value: scalars, comma-separated strings, lists."""
    if values is None:
        return
    if isinstance(values, str):
        for piece in values.split(","):
            cleaned = normalize_group_name(piece)
            if cleaned:
                yield cleaned
        return
    if isinstance(values, Mapping):
        # Nested objects (``resource_access``-shaped) are ROLES territory, not
        # group names - descending into them would quietly reinterpret the token.
        return
    if isinstance(values, Iterable):
        for item in values:
            yield from _flatten(item)


def _claim_value(claims: Mapping[str, Any], name: str) -> Any:
    """Value at a possibly DOTTED claim path (``realm_access.groups``)."""
    node: Any = claims
    parts = [part for part in name.split(".") if part]
    if not parts:
        return None
    for part in parts[:-1]:
        if not isinstance(node, Mapping):
            return None
        node = node.get(part)
    if not isinstance(node, Mapping):
        return None
    return node.get(parts[-1])


def extract_token_groups(
    claims: Mapping[str, Any] | None,
    claim_names: Sequence[str] | None = None,
) -> list[str]:
    """Every group name the VALIDATED token asserts, deduplicated in order.

    Consults each configured claim (top-level or dotted), accepting lists and
    comma-separated strings. Input is expected to be the OUTPUT of token
    validation - this function performs no signature or audience checking of
    its own.
    """
    if not claims:
        return []
    names = tuple(claim_names) if claim_names is not None else configured_group_claims()
    collected: list[str] = []
    seen: set[str] = set()
    for name in names:
        for raw in _flatten(_claim_value(claims, name)):
            key = raw.casefold()
            if key in seen:
                continue
            seen.add(key)
            collected.append(raw)
    return collected


def group_match_forms(group: str) -> tuple[str, ...]:
    """Forms a group name is comparable in: full path first, then its leaf.

    Keycloak emits hierarchical paths (``/iacgenie/platform-leads``) while an
    administrator naturally types the leaf they see in the console; accepting
    both spares a confusing afternoon. Ordering keeps the fuller form first so
    diagnostics quote what the token really said.
    """
    normalized = normalize_group_name(group)
    if not normalized:
        return ()
    leaf = normalize_group_name(normalized.rsplit("/", 1)[-1])
    forms = [normalized]
    if leaf and leaf.casefold() != normalized.casefold():
        forms.append(leaf)
    return tuple(forms)


@dataclass(frozen=True)
class MappedRole:
    """Outcome of matching a token's groups against the mapping table."""

    #: CANONICAL role as STORED (``owner`` / ``admin`` / ``member`` / ``viewer``
    #: - the vocabulary of ``org_memberships``, migration 041/045).
    role: str
    #: The mapping row's group spelling that produced it.
    group: str
    #: Every configured group that matched (diagnostics: "these all fired").
    matched: tuple[str, ...] = ()

    @property
    def backend_role(self) -> str:
        """The same decision in the BACKEND/TOKEN vocabulary.

        THE WORD ``admin`` MEANS DIFFERENT THINGS ON THE TWO SIDES: canonical
        ``admin`` is an organisational administrator, while a bare ``admin`` in
        a token claim is the LEGACY platform admin - which
        ``services.permissions.to_canonical_role`` faithfully reads back as
        ``owner``. Publishing a canonical ``admin`` into a token-shaped field
        would therefore PROMOTE the bearer to operator. Callers putting the
        suggestion somewhere a token claim lives (``middleware.jwt_validator``)
        must emit THIS spelling; the round trip is lossless by construction
        (``admin -> project-admin -> admin``).
        """
        from services.permissions import to_backend_role

        return to_backend_role(self.role)

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "backend_role": self.backend_role,
            "group": self.group,
            "matched": list(self.matched),
        }


def resolve_role_for_groups(
    groups: Iterable[str],
    mappings: Sequence[Mapping[str, Any]] | None = None,
) -> MappedRole | None:
    """Match token groups against mapping rows; STRONGEST configured role wins.

    Deterministic on ties (alphabetical by group spelling) so two workers never
    disagree about what a token hints at. Disabled rows contribute nothing.
    """
    if not mappings:
        return None
    wanted: set[str] = set()
    for group in groups or ():
        for form in group_match_forms(str(group)):
            wanted.add(form.casefold())
    if not wanted:
        return None

    hits: list[tuple[int, str, str, str]] = []
    matched_all: list[str] = []
    for row in mappings:
        row_group = normalize_group_name(row.get("idp_group"))
        if not row_group:
            continue
        if row.get("enabled") is False:
            continue
        forms = {form.casefold() for form in group_match_forms(row_group)}
        overlap = wanted & forms
        if not overlap:
            continue
        role = str(row.get("role") or "")
        if role not in MAPPABLE_ROLES:
            # A hand-edited row must never smuggle an unknown role into authZ.
            logger.warning(
                "idp_group_mapping: ignoring row for %r with unrecognized role %r",
                row_group,
                role,
            )
            continue
        matched_all.append(row_group)
        # (precedence, case-folded tiebreak, role, row spelling as displayed)
        hits.append((ROLE_PRECEDENCE[role], row_group.casefold(), role, row_group))

    if not hits:
        return None
    hits.sort()
    _, _, winning_role, winning_group = hits[0]
    return MappedRole(
        role=winning_role,
        group=winning_group,
        matched=tuple(matched_all),
    )


# ---------------------------------------------------------------------------
# Cache / degradation bookkeeping
# ---------------------------------------------------------------------------


def clear_cache() -> None:
    """Drop the mapping snapshot AND the unavailable-cooldown (tests, operators)."""
    global _cache, _unavailable_until
    with _cache_lock:
        _cache = None
        _unavailable_until = 0.0


def _mark_unavailable(reason: str) -> None:
    global _unavailable_until
    _unavailable_until = time.monotonic() + _UNAVAILABLE_COOLDOWN_SECONDS
    logger.debug("idp_group_mapping: suspending lookups for %.0fs (%s)", _UNAVAILABLE_COOLDOWN_SECONDS, reason)


# ---------------------------------------------------------------------------
# Storage (thin DAO over migration 045's table)
# ---------------------------------------------------------------------------


class IdpGroupMappingRepository:
    """CRUD over ``idp_group_mappings`` (admin-rate writes, token-rate reads)."""

    def __init__(self, engine: Any = None) -> None:
        self._engine = engine

    @property
    def engine(self) -> Any:
        """Engine SHARED with the tenancy tables - one pool, not two.

        Injected engines (tests, co-located writers) win; otherwise the org
        repository singleton supplies the pool, mirroring how
        ``routers/orgs.py`` reaches its audit writer.
        """
        if self._engine is not None:
            return self._engine
        from repositories.org_repository import get_org_repository

        return get_org_repository().engine

    def _query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        from sqlalchemy import text

        with self.engine.connect() as connection:
            result = connection.execute(text(sql), params or {})
            return [dict(row) for row in result.mappings()]

    def _execute(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        from sqlalchemy import text

        with self.engine.begin() as connection:
            result = connection.execute(text(sql), params or {})
            return [dict(row) for row in result.mappings()] if result.returns_rows else []

    # -- reads ---------------------------------------------------------------

    def list_mappings(self, *, include_disabled: bool = True) -> list[dict[str, Any]]:
        clause = "" if include_disabled else "WHERE enabled"
        sql = f"""
            SELECT * FROM idp_group_mappings
            {clause}
            ORDER BY idp_group
        """
        return self._query(sql)

    def get_mapping(self, group: str) -> dict[str, Any] | None:
        """Row for ``group``, matched case-insensitively (None when absent)."""
        needle = normalize_group_name(group).casefold()
        for row in self.list_mappings():
            if normalize_group_name(row.get("idp_group")).casefold() == needle:
                return row
        return None

    def get_mapping_by_id(self, mapping_id: str) -> dict[str, Any] | None:
        sql = "SELECT * FROM idp_group_mappings WHERE id = CAST(:id AS uuid)"
        rows = self._query(sql, {"id": str(mapping_id)})
        return rows[0] if rows else None

    # -- writes --------------------------------------------------------------

    def upsert_mapping(
        self,
        group: str,
        role: str,
        *,
        enabled: bool = True,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Insert, or REPLACE the row for an equivalent group spelling.

        Equivalence is case-insensitive on purpose: ``Platform-Leads`` and
        ``platform-leads`` are the same Keycloak group to the resolver, so
        storing both would make the winner depend on row order.
        """
        group = normalize_group_name(group)
        if not group:
            raise InvalidGroupNameError("idp_group is required")
        if len(group) > GROUP_NAME_MAX_LENGTH:
            raise InvalidGroupNameError(
                f"idp_group exceeds {GROUP_NAME_MAX_LENGTH} characters"
            )
        if role not in MAPPABLE_ROLES:
            raise InvalidMappingRoleError(
                f"role must be one of {MAPPABLE_ROLES}, got {role!r}"
            )
        note_text = (note or "").strip()
        if len(note_text) > NOTE_MAX_LENGTH:
            raise IdpGroupMappingError(f"note exceeds {NOTE_MAX_LENGTH} characters")

        existing = self.get_mapping(group)
        params = {
            "group": group,
            "role": role,
            "enabled": bool(enabled),
            "note": note_text or None,
        }
        if existing is not None:
            rows = self._execute(
                """
                UPDATE idp_group_mappings
                SET role = :role, enabled = :enabled, note = :note, updated_at = NOW()
                WHERE id = CAST(:id AS uuid)
                RETURNING *
                """,
                {**params, "id": str(existing["id"])},
            )
        else:
            rows = self._execute(
                """
                INSERT INTO idp_group_mappings (idp_group, role, enabled, note)
                VALUES (:group, :role, :enabled, :note)
                RETURNING *
                """,
                params,
            )
        clear_cache()
        return rows[0] if rows else {}

    def delete_mapping(self, mapping_id: str) -> bool:
        """Delete by id; ``False`` when no such row.

        Storage failures PROPAGATE: "gone" and "cannot reach the database" are
        different facts, and the admin API codes them differently (404 vs 503).
        """
        from sqlalchemy import text

        sql = "DELETE FROM idp_group_mappings WHERE id = CAST(:id AS uuid)"
        with self.engine.begin() as connection:
            result = connection.execute(text(sql), {"id": str(mapping_id)})
        deleted = bool(result.rowcount)
        if deleted:
            clear_cache()
        return deleted


# ---------------------------------------------------------------------------
# Snapshot loading + the public suggestion API
# ---------------------------------------------------------------------------


def load_active_mappings(
    *,
    repository: Any = None,
    force_refresh: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Cached snapshot of ENABLED mapping rows (``()`` when unavailable)."""
    global _cache
    if not mapping_enabled():
        return ()
    now = time.monotonic()
    if _unavailable_until > now:
        return ()
    with _cache_lock:
        if not force_refresh and _cache is not None and (now - _cache[0]) < CACHE_TTL_SECONDS:
            return _cache[1]
    try:
        # Anything with ``list_mappings`` is accepted, so tests (and callers
        # already holding a pooled DAO) supply their own; the default stands up
        # the shared-pool DAO.
        dao = repository if repository is not None else IdpGroupMappingRepository()
        rows = tuple(dao.list_mappings(include_disabled=False))
    except Exception:  # noqa: BLE001 - unmigrated/degraded DB must not break auth
        _mark_unavailable("mapping lookup failed")
        return ()
    with _cache_lock:
        _cache = (time.monotonic(), rows)
    return rows


def extract_suggested_role(
    claims: Mapping[str, Any] | None,
    *,
    repository: Any = None,
    force_refresh: bool = False,
) -> MappedRole | None:
    """The role a VALIDATED token's groups hint at, or ``None``.

    Cheap short-circuit first: a token with no group-like claim never touches
    the database, which keeps the common case free of I/O on the request path.
    """
    if not mapping_enabled():
        return None
    groups = extract_token_groups(claims)
    if not groups:
        return None
    mappings = load_active_mappings(
        repository=repository, force_refresh=force_refresh
    )
    if not mappings:
        return None
    return resolve_role_for_groups(groups, mappings)


def suggest_role_for_claims(
    claims: Mapping[str, Any] | None,
    *,
    repository: Any = None,
) -> str | None:
    """Shorthand for :func:`extract_suggested_role` (...).role."""
    mapped = extract_suggested_role(claims, repository=repository)
    return mapped.role if mapped else None
