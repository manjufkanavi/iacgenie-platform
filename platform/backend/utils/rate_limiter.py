# SPDX-License-Identifier: MPL-2.0
"""Rate limiting primitives.

Two key functions live here and the difference matters for tenancy (F8.2):

``client_key_func``
    The historical default - one bucket per CLIENT ADDRESS. Correct for anonymous
    traffic, but on a shared install it also means one noisy tenant can exhaust
    the ceiling agreed for another, and an operator reading the counters cannot
    tell WHO burned the quota.

``org_aware_key_func``
    Bucket per (organisation, client address), keyed through
    :func:`utils.cache_keys.cache_key` so the tenant is the FIRST segment of the
    Redis key. Requests with no verified org (exempt paths, unauthenticated
    probes) fall back to an ``anon:`` bucket - they never borrow a tenant's
    quota, and no tenant's quota is borrowed by them.

Both are pure functions of the request; choosing between them is a routing
decision, not a security one. The isolation property comes from the KEY SCHEME,
which is why it is centralised in ``utils/cache_keys`` rather than assembled here.
"""

from slowapi import Limiter
from slowapi.util import get_remote_address

from utils.cache_keys import cache_key

# Default rate limiter using the client's IP address
limiter = Limiter(key_func=get_remote_address)

#: Namespace segment for rate-limit buckets.
RATE_LIMIT_NAMESPACE = "ratelimit"

#: Prefix marking buckets that belong to no verified tenant.
ANONYMOUS_PREFIX = "anon"


def client_key_func(request) -> str:
    """Legacy key: one bucket per client address."""
    return get_remote_address(request)


def org_aware_key_func(request) -> str:
    """Key: ``org:<org_id>:ratelimit:<client-address>``, or an anon bucket."""
    org_id = getattr(getattr(request, "state", None), "org_id", None)
    remote = get_remote_address(request)
    if not org_id:
        return f"{ANONYMOUS_PREFIX}:{remote}"
    return cache_key(org_id, RATE_LIMIT_NAMESPACE, remote)


def build_org_limiter() -> Limiter:
    """A :class:`~slowapi.Limiter` whose buckets are per-org AND per-client."""
    return Limiter(key_func=org_aware_key_func)
