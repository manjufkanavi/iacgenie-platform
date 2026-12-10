# SPDX-License-Identifier: MPL-2.0
"""Org partitioning of OBJECT STORAGE paths and of the notification feed (F8.2 C).

Two "last mile" surfaces where a tenant identifier has to be baked in at the
CENTRAL builder rather than per caller:

  * MinIO/S3 object keys - ``services.state_backend.state_key`` and
    ``services.state_versions.version_object_key`` / ``namespace_versions_prefix``.
    Historic shape must stay BYTE-IDENTICAL when no org is supplied (existing
    objects must remain reachable), and an org must never be able to traverse out
    of its own folder.
  * the notification feed - ``services.notification_service.feed_scope`` composes
    the owner+org predicate once (U0.1, P0-2 cross-tenant leak) instead of every
    caller re-spelling it.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_tenancy_storage_and_feeds.py -q
"""

from __future__ import annotations

import pytest

from services import state_backend, state_versions
from services.notification_service import feed_scope

ALPHA = "11111111-1111-1111-1111-111111111111"
BETA = "22222222-2222-2222-2222-222222222222"


# ---------------------------------------------------------------------------
# State object keys
# ---------------------------------------------------------------------------


def test_state_key_without_an_org_keeps_its_historic_shape():
    assert state_backend.state_key("p1", "s1") == "iacgenie/states/p1/s1.tfstate"
    assert state_backend.state_key("p1", "s1", "custom") == "custom/p1/s1.tfstate"


def test_state_key_with_an_org_partitions_under_one_folder_per_tenant():
    scoped = state_backend.state_key("p1", "s1", org_id=ALPHA)
    assert scoped == f"iacgenie/states/org/{ALPHA}/p1/s1.tfstate"
    assert scoped != state_backend.state_key("p1", "s1", org_id=BETA)
    # Listing one tenant's states is a prefix scan of its own folder.
    assert scoped.startswith(f"iacgenie/states/org/{ALPHA}/")


@pytest.mark.parametrize("hostile", ["../etc", "..", "/", "", None, "a/b/c", "%2e%2e/"])
def test_hostile_org_values_cannot_escape_their_folder(hostile):
    key = state_backend.state_key("p1", "s1", "custom", org_id=hostile)
    assert ".." not in key
    assert key.startswith("custom/")
    segment = state_backend.org_path_segment(hostile)
    if not segment:
        # Nothing nameable => the historic (unscoped) shape, never a blank folder.
        assert key == "custom/p1/s1.tfstate"
    else:
        assert "/org/" in key
        assert key.startswith(f"custom/{segment}/")


def test_snapshot_keys_insert_the_org_folder_after_the_versions_subdir():
    historic = state_versions.version_object_key(
        prefix="", namespace="p1", stamp="20260101T000000", sid="sess-abcdef"
    )
    scoped = state_versions.version_object_key(
        prefix="", namespace="p1", stamp="20260101T000000", sid="sess-abcdef", org_id=ALPHA
    )
    assert historic == "iacgenie/states/_versions/p1/20260101T000000-sess-abc.tfstate"
    assert scoped == (
        f"iacgenie/states/_versions/org/{ALPHA}/p1/20260101T000000-sess-abc.tfstate"
    )
    assert scoped.startswith(f"iacgenie/states/_versions/org/{ALPHA}/")


def test_listing_prefix_follows_the_same_partitioning_as_the_objects():
    assert state_versions.namespace_versions_prefix("", "p1") == (
        "iacgenie/states/_versions/p1"
    )
    assert state_versions.namespace_versions_prefix("", "p1", ALPHA) == (
        f"iacgenie/states/_versions/org/{ALPHA}/p1"
    )


def test_central_builder_is_shared_so_live_and_snapshot_paths_agree():
    live = state_backend.state_key("p1", "s1", org_id=ALPHA)
    snapshot = state_versions.version_object_key(
        prefix="", namespace="p1", stamp="20260101T000000", sid="s1", org_id=ALPHA
    )
    assert live.split("/org/")[1].split("/")[0] == ALPHA
    assert snapshot.split("/org/")[1].split("/")[0] == ALPHA


# ---------------------------------------------------------------------------
# Notification feed scope (U0.1)
# ---------------------------------------------------------------------------


def test_feed_scope_always_pins_the_owner():
    scope = feed_scope("u1")
    assert "user_id = %(user_id)s" in scope.clause
    assert scope.params == {"user_id": "u1"}
    assert scope.scoped is False, "no org => the caller is told, not silently widened"


def test_feed_scope_adds_the_org_once_it_is_verified():
    scope = feed_scope("u1", ALPHA)
    assert scope.clause == "user_id = %(user_id)s AND org_id = %(org_id)s"
    assert scope.params == {"user_id": "u1", "org_id": ALPHA}
    assert scope.scoped is True


def test_feed_scope_refuses_an_ownerless_feed():
    with pytest.raises(ValueError):
        feed_scope("")
    with pytest.raises(ValueError):
        feed_scope(None)


def test_feed_scope_coerces_values_to_strings_for_safe_binding():
    scope = feed_scope(42, 7)
    assert scope.params == {"user_id": "42", "org_id": "7"}
