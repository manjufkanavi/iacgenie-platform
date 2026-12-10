# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the pure helpers of repositories.org_repository (F8.1).

These cover the invitation-token crypto helpers and role vocabulary WITHOUT
touching a database. The full repository behaviour (issue/accept/revoke
lifecycle, backfill interplay) is exercised by
``tests/test_org_repository_integration.py`` against a real PostgreSQL.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_org_repository_unit.py -q
"""

import hashlib

import pytest

from repositories.org_repository import (
    INVITE_TOKEN_BYTES,
    ORG_ROLES,
    InvalidRoleError,
    InviteError,
    OrgRepository,
    generate_invite_token,
    hash_invite_token,
    normalize_email,
)


class TestHashInviteToken:
    def test_matches_plain_sha256_hexdigest(self):
        plaintext = "some-plaintext-token"
        assert hash_invite_token(plaintext) == hashlib.sha256(
            plaintext.encode("utf-8")
        ).hexdigest()

    def test_is_deterministic_and_index_lookup_shape(self):
        # Equality lookups on token_hash rely on determinism; 64-char hex is
        # the VARCHAR(64) column width from migration 041.
        digest = hash_invite_token("abc")
        assert digest == hash_invite_token("abc")
        assert len(digest) == 64
        assert all(c in "0123456789abcdef" for c in digest)

    def test_distinct_inputs_give_distinct_hashes(self):
        assert hash_invite_token("aaa") != hash_invite_token("bbb")

    def test_does_not_leak_plaintext(self):
        plaintext = generate_invite_token()
        assert plaintext not in hash_invite_token(plaintext)


class TestGenerateInviteToken:
    def test_unique_across_calls(self):
        tokens = {generate_invite_token() for _ in range(200)}
        assert len(tokens) == 200

    def test_entropy_width(self):
        # token_urlsafe(32) => 43 URL-safe chars; far beyond brute force.
        token = generate_invite_token()
        assert len(token) >= 40
        assert INVITE_TOKEN_BYTES == 32


class TestNormalizeEmail:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("  Foo.Bar@Example.COM ", "foo.bar@example.com"),
            ("MiXeD@CaSe.io", "mixed@case.io"),
            ("", ""),
        ],
    )
    def test_trim_and_lower(self, raw, expected):
        assert normalize_email(raw) == expected


class TestRoleVocabulary:
    def test_roles_tuple(self):
        assert ORG_ROLES == ("owner", "admin", "member", "viewer")

    def test_invalid_role_rejected_before_db_hit(self):
        repo = OrgRepository.__new__(OrgRepository)  # no engine needed: validation first
        with pytest.raises(InvalidRoleError):
            repo.upsert_member("org", "user", role="superuser")
        with pytest.raises(InvalidRoleError):
            repo.set_project_override("user", "proj", role="root")


class TestInviteErrorCodeSurface:
    def test_invite_error_carries_code(self):
        err = InviteError("expired", "boom")
        assert err.code == "expired"
        assert str(err) == "boom"