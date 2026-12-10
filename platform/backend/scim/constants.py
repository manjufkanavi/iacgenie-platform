# SPDX-License-Identifier: MPL-2.0
"""Closed vocabulary for the SCIM 2.0 surface (P5.4 / EVOLUTION-PLAN F8.10).

URNs, caps and the kill switch live HERE and nowhere else: the wire-format
builders (:mod:`scim.protocol`), the filter parser (:mod:`scim.filters`), the
credential store (:mod:`scim.tokens`) and the HTTP glue
(:mod:`routers.scim`) all read from this module, so a rename is one edit and a
typo cannot silently produce a schema URI no IdP recognises.

KEEPING THIS PACKAGE FRAMEWORK-FREE
-----------------------------------
Nothing here imports FastAPI, SQLAlchemy or any other web/ORM dependency: the
constants are plain data. That is the property that makes the eventual move to
``ee/`` mechanical (see the package docstring in :mod:`scim`).
"""

from __future__ import annotations

import os

# ---------------------------------------------------------------------------
# Schema URNs - RFC 7643 §3 / RFC 7644 §3
# ---------------------------------------------------------------------------

#: Core User resource (RFC 7643 §4.1).
USER_SCHEMA_URI = "urn:ietf:params:scim:schemas:core:2.0:User"

#: Core Group resource (RFC 7643 §4.2).
GROUP_SCHEMA_URI = "urn:ietf:params:scim:schemas:core:2.0:Group"

#: Message envelopes (RFC 7644 §3).
LIST_RESPONSE_SCHEMA_URI = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SEARCH_REQUEST_SCHEMA_URI = "urn:ietf:params:scim:api:messages:2.0:SearchRequest"
ERROR_SCHEMA_URI = "urn:ietf:params:scim:api:messages:2.0:Error"
PATCH_OPERATION_SCHEMA_URI = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

#: Which schema URI describes which resource - drives ``meta.resourceType``
#: and the ``Location`` header shape.
RESOURCE_SCHEMAS: dict[str, str] = {
    "User": USER_SCHEMA_URI,
    "Group": GROUP_SCHEMA_URI,
}

#: Content type SCIM clients negotiate (RFC 7644 §3.12 aside, it is the norm).
SCIM_CONTENT_TYPE = "application/scim+json"

# ---------------------------------------------------------------------------
# Paging bounds (RFC 7644 §3.4.2.4 - ``startIndex`` is 1-BASED)
# ---------------------------------------------------------------------------

#: ``count`` omitted => this many resources per page.
DEFAULT_PAGE_SIZE = 100

#: Hard ceiling. §8 of the evolution plan forbids unbounded listings, and an
#: IdP asking for ``count=100000`` must not pull the whole roster in one shot.
MAX_PAGE_SIZE = 200

#: ``startIndex`` below 1 is clamped to 1 rather than rejected (interoperability:
#: several connectors omit or mis-number it).
MIN_START_INDEX = 1

# ---------------------------------------------------------------------------
# Field bounds - mirrored by migration 046's column widths
# ---------------------------------------------------------------------------

DISPLAY_NAME_MAX_LENGTH = 255
EXTERNAL_ID_MAX_LENGTH = 255
NAME_PART_MAX_LENGTH = 200
USERNAME_MAX_LENGTH = 320

# ---------------------------------------------------------------------------
# Role vocabulary crossing the SCIM boundary
# ---------------------------------------------------------------------------

#: Roles a SCIM group may confer. ``owner`` is WITHHELD on purpose: ownership
#: transfer is a two-row ceremony owned by ``routers/orgs.py``, and an IdP push
#: must never mint a second owner (same stance as ``_ASSIGNABLE_ROLES`` there).
SCIM_ASSIGNABLE_ROLES: tuple[str, ...] = ("admin", "member", "viewer")

#: Applied when a provisioned principal names no group the mapping knows.
DEFAULT_PROVISIONED_ROLE = "member"

# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

#: Entropy of a freshly issued SCIM token (bytes => 256 bits).
SCIM_TOKEN_BYTES = 32

#: Visible prefix, so a leaked screenshot or a proxy log is identifiable.
SCIM_TOKEN_PREFIX = "iscim_"

#: Characters of the secret kept in cleartext (``token_hint``) purely so an
#: operator can recognise WHICH credential a row is. Never a usable fragment.
TOKEN_HINT_CHARS = 6

# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------

ENABLED_ENV_VAR = "SCIM_ENABLED"

#: Spellings of ``SCIM_ENABLED`` that switch the surface OFF.
DISABLED_WORD_SPELLINGS = frozenset({"0", "false", "no", "off"})


def scim_enabled() -> bool:
    """Truthy unless ``SCIM_ENABLED`` says otherwise (mirror of F8.7's switch).

    Defaults ON: an install that provisions nobody simply never issues a token,
    whereas a default-OFF switch would make the feature invisible until an
    operator hunts for the variable.
    """
    raw = os.getenv(ENABLED_ENV_VAR, "").strip().lower()
    if not raw:
        return True
    return raw not in DISABLED_WORD_SPELLINGS
