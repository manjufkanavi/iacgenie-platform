# SPDX-License-Identifier: MPL-2.0
"""Org-prefixed cache keys - one function so every tenant-scoped key agrees.

WHY THIS MODULE EXISTS
----------------------
Cache keys are the fastest way to leak a tenant: a Redis ``GET`` on a key that
forgot the tenant identifier serves organisation A's artefacts to organisation B
with a 200 and no log line. Postgres RLS (migration 043) cannot help there - the
cache is not a table - so the isolation has to live in the KEY itself.

The contract is deliberately boring and total::

    cache_key(org_id, namespace, *parts) -> "org:{org_id}:{namespace}:{parts}"

* the ORGANISATION is always the first segment, so a wildcard scan
  (``SCAN MATCH org:<id>:*``) can enumerate - or purge - exactly one tenant and
  nothing else;
* the NAMESPACE separates concerns (``deployments``, ``pricing``, ``ratelimit``)
  and doubles as the eviction granularity;
* remaining PARTS are the record's own discriminators, sanitised so a crafted
  value cannot forge a separator and impersonate another namespace.

Anything that stores tenant data must build its key HERE. Callers that assemble
strings by hand reintroduce the bug this module exists to prevent, which is why
the isolation suite discovers this builder rather than trusting a convention.

Redis-specific notes
--------------------
Keys are ASCII, colon-delimited (the Redis convention, and what cluster hash-tag
tooling expects) and never contain whitespace. Values are lower-cased nowhere:
UUIDs from Postgres are already canonical, and folding case would hide a genuine
mismatch between a JWT claim and a stored org id.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

#: Separator between key segments. Colons are the Redis house style.
SEPARATOR = ":"

#: Fixed leading segment. Keeps "is this key tenant-scoped?" a prefix test.
ORG_SEGMENT = "org"

#: Everything OUTSIDE this set is collapsed. The separator itself is deliberately
#: absent: allowing ":" in a part would let a caller manufacture extra segments
#: (and hop namespaces), and "*" would turn a key into a SCAN pattern.
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9_.=@-]+")


def sanitize_part(part: Any) -> str:
    """Flatten one key segment into something that cannot break the scheme.

    Slashes, spaces, wildcards and separators are collapsed to ``-``; the result
    is never empty-valued enough to shift the remaining segments sideways.
    """
    text = str(part if part is not None else "")
    cleaned = _UNSAFE_CHARS.sub("-", text.strip())
    return cleaned.strip("-") or "_"


def org_cache_prefix(org_id: Any) -> str:
    """Prefix owning every key belonging to ``org_id`` (``org:<id>:``).

    Usable directly as a ``SCAN MATCH`` pattern basis and as an eviction unit:
    deleting an organisation is ``SCAN`` + ``DEL`` over this prefix, which by
    construction cannot touch a neighbour.
    """
    return f"{ORG_SEGMENT}{SEPARATOR}{sanitize_part(org_id)}{SEPARATOR}"


def cache_key(org_id: Any, namespace: Any, *parts: Any) -> str:
    """Build the tenant-scoped cache key for one record or bucket.

    >>> cache_key("11111111-1111-1111-1111-111111111111", "deployments", "dep-1")
    'org:11111111-1111-1111-1111-111111111111:deployments:dep-1'

    ``org_id`` is REQUIRED and positional-first: a key builder that tolerates a
    missing tenant produces exactly the collision-free-looking keys that leak.
    An empty or bogus org is sanitised into a segment that matches no real
    tenant, so the failure is a MISS rather than a HIT on somebody else's data.
    """
    if org_id is None or str(org_id).strip() == "":
        raise ValueError("cache_key requires an org_id - unscoped cache keys leak tenants")
    segments: list[str] = [ORG_SEGMENT, sanitize_part(org_id), sanitize_part(namespace)]
    segments.extend(sanitize_part(part) for part in parts)
    return SEPARATOR.join(segment for segment in segments if segment != "")


def cache_key_many(org_id: Any, namespace: Any, parts: Iterable[Any]) -> list[str]:
    """Batch form of :func:`cache_key` - same scheme, one call per element."""
    return [cache_key(org_id, namespace, part) for part in parts]


def belongs_to_org(key: Any, org_id: Any) -> bool:
    """True when ``key`` was minted for ``org_id`` (defensive cross-check).

    Cheap insurance for code that receives a key from elsewhere - a queue
    payload, a cached invalidation list - and is tempted to trust it.
    """
    return str(key or "").startswith(org_cache_prefix(org_id))
