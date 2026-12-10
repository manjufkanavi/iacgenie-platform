# SPDX-License-Identifier: MPL-2.0
"""SCIM 2.0 wire format - the shapes clients actually parse (P5.4).

RFC 7643 §4 (User/Group resources, ``meta``), RFC 7644 §3.4 (listing envelope,
paging) and §3.12 (the Error envelope). Everything here is PURE DATA: plain
dicts built from plain inputs, no FastAPI, no ORM. :mod:`routers.scim` is the
only module that turns these into HTTP responses, which keeps the whole
``scim/`` package liftable into ``ee/`` without dragging the web layer along.

ERRORS SPEAK SCIM, NOT THE HOUSE ENVELOPE
-----------------------------------------
``routers/orgs.py`` answers failures with ``{"error", "message", "code"}``.
A SCIM client parses ``{"schemas": [...Error], "status", "scimType",
"detail"}`` (§3.12) and understands NOTHING else - an Okta connector showing
"[HTTP 404]" instead of a reason is the classic symptom. So failures here are
raised as :class:`ScimApiError` carrying a SCIM ``scimType``, and converted at
the boundary. The house envelope is deliberately NOT emitted on ``/scim``: two
error dialects on one prefix guarantees a client mishandles one of them.

``meta.location`` IS ABSOLUTE-PATH-SHAPED ("/scim/v2/Users/<id>") because the
connector builds subsequent calls from it; the router mounts at that prefix
verbatim (``app_factory`` wires ``/scim``), so the value never lies.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from scim.constants import (
    DEFAULT_PAGE_SIZE,
    GROUP_SCHEMA_URI,
    LIST_RESPONSE_SCHEMA_URI,
    MAX_PAGE_SIZE,
    MIN_START_INDEX,
    RESOURCE_SCHEMAS,
    USER_SCHEMA_URI,
)

# The error vocabulary lives in :mod:`scim.errors` (kept separate so the
# filter parser and the provisioning service can raise refusals without pulling
# in the resource builders). Re-exported here so either module satisfies a
# caller importing from the other's namespace.
from scim.errors import (  # noqa: F401 - deliberate re-export
    ERR_INVALID_AUTH,
    ERR_INVALID_AUTH_Z,
    ERR_INVALID_FILTER,
    ERR_INVALID_OPERATION,
    ERR_INVALID_SYNTAX,
    ERR_INVALID_VALUE,
    ERR_NOT_FOUND,
    ERR_UNIQUENESS,
    ERR_UNSUPPORTED,
    ScimApiError,
    error_body,
)

# ---------------------------------------------------------------------------
# Time + scalar coercions
# ---------------------------------------------------------------------------


def to_iso(moment: Any) -> str | None:
    """Render a stored moment as an RFC 7643 ``dateTime`` string.

    Tolerates the three shapes the platform produces: aware ``datetime``, NAIVE
    ``datetime`` (assumed UTC - SQLite hands those back) and an already-rendered
    string. ``None`` stays ``None`` rather than inventing "now".
    """
    if moment is None:
        return None
    if isinstance(moment, datetime):
        value = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(moment)


_TRUE_WORDS = frozenset({"true", "1", "yes", "on"})
_FALSE_WORDS = frozenset({"false", "0", "no", "off"})


def as_boolean(value: Any, *, default: bool = True) -> bool:
    """Coerce a SCIM boolean.

    Connectors send JSON booleans, but LDAP-flavoured bridges send ``"TRUE"``
    and ``1``. Absent means ``default`` (a User without ``active`` is active -
    RFC 7643 §4.1 leaves it unspecified and every major IdP assumes active).
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    return default


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


def meta_block(
    *,
    resource_type: str,
    resource_id: str,
    created: Any = None,
    modified: Any = None,
    location_base: str = "",
    version: str = "W/\"1\"",
) -> dict[str, Any]:
    """The ``meta`` block (RFC 7643 §3.1)."""
    meta: dict[str, Any] = {
        "resourceType": resource_type,
        "created": to_iso(created),
        "lastModified": to_iso(modified) or to_iso(created),
        "location": f"{location_base.rstrip('/')}/{resource_id}",
        "version": version,
        "type": RESOURCE_SCHEMAS.get(resource_type),
    }
    return meta


def user_resource(
    *,
    resource_id: str,
    user_name: str,
    given_name: str | None = None,
    family_name: str | None = None,
    active: bool = True,
    external_id: str | None = None,
    nick_name: str | None = None,
    groups: Sequence[Mapping[str, Any]] | None = None,
    created: Any = None,
    modified: Any = None,
    location_base: str = "/scim/v2/Users",
    role: str | None = None,
) -> dict[str, Any]:
    """A core:User resource.

    ``role`` is an EXTRA convenience attribute (the canonical org role the
    principal holds). It is not part of RFC 7643, but it costs nothing - the
    schema list declares only the core URI, and clients ignore unknown members -
    and it saves an operator a round trip when wondering "did that group push
    actually take?".
    """
    name: dict[str, Any] = {}
    if given_name:
        name["givenName"] = given_name
    if family_name:
        name["familyName"] = family_name
    resource: dict[str, Any] = {
        "schemas": [USER_SCHEMA_URI],
        "id": str(resource_id),
        "userName": user_name,
        "active": bool(active),
    }
    if name or nick_name:
        if nick_name:
            name["nickName"] = nick_name
        resource["name"] = name
    if external_id:
        resource["externalId"] = str(external_id)
    resource["groups"] = list(groups or [])
    if role:
        resource["role"] = role
    resource["meta"] = meta_block(
        resource_type="User",
        resource_id=str(resource_id),
        created=created,
        modified=modified,
        location_base=location_base,
    )
    return resource


def group_resource(
    *,
    resource_id: str,
    display_name: str,
    members: Iterable[Mapping[str, Any]] | None = None,
    external_id: str | None = None,
    created: Any = None,
    modified: Any = None,
    location_base: str = "/scim/v2/Groups",
    role: str | None = None,
) -> dict[str, Any]:
    """A core:Group resource (``members`` echoes the IdP-synced roster)."""
    resource: dict[str, Any] = {
        "schemas": [GROUP_SCHEMA_URI],
        "id": str(resource_id),
        "displayName": display_name,
        "members": list(members or []),
    }
    if external_id:
        resource["externalId"] = str(external_id)
    if role:
        resource["role"] = role
    resource["meta"] = meta_block(
        resource_type="Group",
        resource_id=str(resource_id),
        created=created,
        modified=modified,
        location_base=location_base,
    )
    return resource


# ---------------------------------------------------------------------------
# Listing envelope + paging arithmetic
# ---------------------------------------------------------------------------


def clamp_paging(start_index: Any, count: Any) -> tuple[int, int]:
    """Normalise ``startIndex``/``count`` into ``(start_index, page_size)``.

    ``startIndex`` is 1-BASED per RFC 7644 §3.4.2.4; junk falls back to the
    defaults rather than 500-ing an IdP mid-sync.
    """
    try:
        start = int(start_index)
    except (TypeError, ValueError):
        start = MIN_START_INDEX
    start = max(MIN_START_INDEX, start)

    try:
        size = int(count)
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    size = min(max(size, 1), MAX_PAGE_SIZE)
    return start, size


def slice_page(items: Sequence[Any], start_index: int, page_size: int) -> list[Any]:
    """The window ``[start_index, start_index + page_size)`` (1-based)."""
    low = max(MIN_START_INDEX, int(start_index)) - 1
    return list(items[low : low + int(page_size)])


def list_response(
    resources: Sequence[Any],
    *,
    total_results: int,
    start_index: int,
    items_per_page: int,
) -> dict[str, Any]:
    """The §3.4 ListResponse envelope.

    ``itemsPerPage`` reports the REQUESTED window size (what the client asked
    for), not the length of this particular page - the difference matters to
    connectors deciding whether to fetch another page.
    """
    return {
        "schemas": [LIST_RESPONSE_SCHEMA_URI],
        "totalResults": int(total_results),
        "itemsPerPage": int(items_per_page),
        "startIndex": int(start_index),
        "Resources": list(resources),
    }
