# SPDX-License-Identifier: MPL-2.0
"""Contract tests for the org-prefixed key scheme (F8.2 Phase C).

The scheme is the isolation mechanism for everything that is NOT a table - Redis
keys, pub/sub channels, rate-limit buckets. These tests pin the properties that
matter when a cache serves data across tenants:

  * the ORG is the first segment (a ``SCAN``/purge can bound itself to one tenant);
  * two tenants never collide, and a crafted part cannot forge a separator;
  * a missing org is REFUSED, not defaulted (an unscoped key looks innocent and
    leaks);
  * the Redis/pub-sub and rate-limit helpers delegate to the SAME builder rather
    than re-spelling the scheme.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cache_keys.py -q
"""

from __future__ import annotations

import pytest

from config.redis import (
    PIPELINE_CHANNEL_NAMESPACE,
    legacy_pipeline_channel,
    pipeline_channel,
    pipeline_channel_prefix,
)
from utils.cache_keys import (
    ORG_SEGMENT,
    SEPARATOR,
    belongs_to_org,
    cache_key,
    cache_key_many,
    org_cache_prefix,
    sanitize_part,
)
from utils.rate_limiter import (
    ANONYMOUS_PREFIX,
    RATE_LIMIT_NAMESPACE,
    build_org_limiter,
    client_key_func,
    org_aware_key_func,
)

ALPHA = "11111111-1111-1111-1111-111111111111"
BETA = "22222222-2222-2222-2222-222222222222"


class _Client:
    host = "10.0.0.5"


class _State:
    def __init__(self, org_id):
        self.org_id = org_id


class _Request:
    def __init__(self, org_id):
        self.state = _State(org_id)
        self.client = _Client()


# ---------------------------------------------------------------------------
# Scheme
# ---------------------------------------------------------------------------


def test_key_leads_with_the_org_segment():
    key = cache_key(ALPHA, "deployments", "dep-1")
    assert key == f"{ORG_SEGMENT}{SEPARATOR}{ALPHA}{SEPARATOR}deployments{SEPARATOR}dep-1"
    assert key.split(SEPARATOR)[0] == ORG_SEGMENT


def test_two_tenants_never_collide_and_each_contains_only_its_own_org():
    alpha = cache_key(ALPHA, "deployments", "dep-1")
    beta = cache_key(BETA, "deployments", "dep-1")
    assert alpha != beta
    assert ALPHA in alpha and BETA not in alpha
    assert BETA in beta and ALPHA not in beta


def test_same_record_different_namespace_does_not_collide():
    assert cache_key(ALPHA, "deployments", "x") != cache_key(ALPHA, "pricing", "x")


def test_parts_cannot_forge_a_separator_or_a_glob():
    forged = cache_key(ALPHA, "deployments", "dep:pricing:*")
    assert "*" not in forged
    # A colon inside a part must not manufacture a new segment: the namespace
    # stays in slot 2 and the key can never be LONGER than a well-formed one.
    assert forged.split(SEPARATOR)[2] == "deployments"
    assert forged.count(SEPARATOR) <= cache_key(ALPHA, "deployments", "x").count(SEPARATOR)
    assert sanitize_part("a:b c*d") == "a-b-c-d"


def test_missing_org_is_refused_instead_of_defaulted():
    for bad in (None, "", "   "):
        with pytest.raises(ValueError):
            cache_key(bad, "deployments", "x")


def test_batch_helper_and_prefix_membership_agree_with_the_singular_form():
    keys = cache_key_many(ALPHA, "artifacts", ["a", "b"])
    assert keys == [cache_key(ALPHA, "artifacts", "a"), cache_key(ALPHA, "artifacts", "b")]
    prefix = org_cache_prefix(ALPHA)
    assert all(belongs_to_org(key, ALPHA) for key in keys)
    assert not belongs_to_org(keys[0], BETA)
    assert prefix.startswith(f"{ORG_SEGMENT}{SEPARATOR}{ALPHA}")


# ---------------------------------------------------------------------------
# Redis pub/sub channels
# ---------------------------------------------------------------------------


def test_pipeline_channels_are_org_scoped_and_refuse_an_unscoped_call():
    channel = pipeline_channel(ALPHA, "run-9")
    assert channel.startswith(org_cache_prefix(ALPHA))
    assert PIPELINE_CHANNEL_NAMESPACE in channel
    assert pipeline_channel_prefix(ALPHA).endswith("*")
    assert pipeline_channel(ALPHA, "run-9") != pipeline_channel(BETA, "run-9")

    with pytest.raises(ValueError):
        pipeline_channel("", "run-9")
    with pytest.raises(ValueError):
        pipeline_channel_prefix(None)


def test_legacy_channel_keeps_its_historical_global_shape():
    assert legacy_pipeline_channel("status") == "pipeline:status"
    assert not legacy_pipeline_channel("status").startswith(ORG_SEGMENT)


# ---------------------------------------------------------------------------
# Rate-limit buckets
# ---------------------------------------------------------------------------


def test_org_aware_bucket_embeds_the_verified_org_and_the_client():
    key = org_aware_key_func(_Request(ALPHA))
    assert key == cache_key(ALPHA, RATE_LIMIT_NAMESPACE, _Client.host)
    assert org_aware_key_func(_Request(ALPHA)) != org_aware_key_func(_Request(BETA))


def test_tenant_less_requests_get_an_anonymous_bucket_never_a_tenants():
    key = org_aware_key_func(_Request(None))
    assert key.startswith(f"{ANONYMOUS_PREFIX}:")
    assert ALPHA not in key


def test_legacy_key_function_is_unchanged_and_the_org_limiter_uses_the_new_one():
    assert client_key_func(_Request(ALPHA)) == _Client.host
    limiter = build_org_limiter()
    assert limiter._key_func is org_aware_key_func
