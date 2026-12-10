# SPDX-License-Identifier: MPL-2.0
"""F8.7 on the token path: ``_extract_role`` and a SYNTHETIC validated token.

The claims here are forged locally (HS256 + an in-test JWKS) so the whole
normalisation block of ``validate_keycloak_token`` runs for real - signature
verification, audience check and all - without a Keycloak, a network or a
database. What is asserted:

* the existing role ladder is UNCHANGED (realm roles, client roles and an
  explicit ``role`` claim all still outrank anything derived from groups);
* a mapped IdP group fills the gap that used to be filled blindly with
  ``member``, and is published as ``suggested_role`` so the UI can explain it;
* the value reaching ``role`` is the BACKEND spelling (canonical ``admin``
  would be read back as the legacy platform admin, i.e. ``owner``);
* a broken or switched-off mapping layer degrades to the old behaviour instead
  of turning a valid token into a 401.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_jwt_validator_group_mapping.py -q
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path
from typing import Any

import pytest
from jose import jwt as pyjwt

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import middleware.jwt_validator as jwt_validator  # noqa: E402
from services import idp_group_mapping as mapping  # noqa: E402

SECRET = "f8-7-unit-test-shared-secret"
KID = "f8-7-test-key"
AUDIENCE = "iacgenie-api"

ROW_LEADS = {"id": "r1", "idp_group": "platform-leads", "role": "admin", "enabled": True}
ROW_VIEWERS = {"id": "r2", "idp_group": "contractors", "role": "viewer", "enabled": True}


class FakeMappingDao:
    """Mapping rows as the resolver sees them (no database involved)."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows if rows is not None else [ROW_LEADS, ROW_VIEWERS]

    def list_mappings(self, *, include_disabled: bool = True) -> list[dict[str, Any]]:
        return [dict(row) for row in self.rows]


def _sign(payload: dict[str, Any]) -> str:
    return pyjwt.encode(payload, SECRET, algorithm="HS256", headers={"kid": KID})


def _jwks() -> dict[str, Any]:
    material = base64.urlsafe_b64encode(SECRET.encode()).decode().rstrip("=")
    return {"keys": [{"kty": "oct", "k": material, "kid": KID, "alg": "HS256"}]}


@pytest.fixture
def signed_token(monkeypatch: pytest.MonkeyPatch):
    """Swap the JWKS fetch for the in-test key; no issuer to verify."""
    monkeypatch.setattr(jwt_validator, "KEYCLOAK_URL", "", raising=False)
    monkeypatch.setattr(jwt_validator, "KEYCLOAK_REALM", "", raising=False)

    async def _fake_fetch() -> dict[str, Any]:
        return _jwks()

    monkeypatch.setattr(jwt_validator, "_fetch_jwks", _fake_fetch)

    def _build(**claims: Any) -> str:
        base = {"sub": "u-1", "email": "someone@example.com", "aud": AUDIENCE}
        base.update(claims)
        return _sign(base)

    return _build


@pytest.fixture(autouse=True)
def _isolated_mapping_state(monkeypatch: pytest.MonkeyPatch):
    """No cache/cooldown bleed, no ambient claim-name override."""
    mapping.clear_cache()
    monkeypatch.delenv(mapping.CLAIM_ENV_VAR, raising=False)
    monkeypatch.delenv(mapping.ENABLED_ENV_VAR, raising=False)
    yield
    mapping.clear_cache()


@pytest.fixture
def mapped(monkeypatch: pytest.MonkeyPatch):
    """Point the resolver at a fixed set of mapping rows."""
    dao = FakeMappingDao()

    def _install() -> None:
        monkeypatch.setattr(
            mapping, "load_active_mappings", lambda **kwargs: tuple(dao.rows)
        )

    _install()
    return dao


# ===========================================================================
# 1. The pre-existing ladder is untouched
# ===========================================================================


def test_realm_roles_still_win() -> None:
    payload = {"realm_access": {"roles": ["offline_access", "platform-admin"]}}
    assert jwt_validator._extract_role(payload, "owner") == "platform-admin"


def test_client_roles_still_win_over_a_group_suggestion() -> None:
    payload = {"resource_access": {"iacgenie-api": {"roles": ["reviewer"]}}}
    assert jwt_validator._extract_role(payload, "admin") == "reviewer"


def test_explicit_top_level_role_claim_still_wins() -> None:
    assert jwt_validator._extract_role({"role": "developer"}, "owner") == "developer"


def test_no_signal_at_all_still_defaults_to_member() -> None:
    assert jwt_validator._extract_role({}, None) == "member"
    assert jwt_validator._extract_role({"sub": "u-1"}, "") == "member"


def test_signature_is_backward_compatible_without_the_new_argument() -> None:
    """Old callers keep working: the suggestion parameter is optional."""
    assert jwt_validator._extract_role({"role": "member"}) == "member"


# ===========================================================================
# 2. The suggestion fills the gap - on a REAL validated token
# ===========================================================================


@pytest.mark.asyncio
async def test_realm_groups_claim_produces_a_suggested_role(signed_token, mapped) -> None:
    claims = await jwt_validator.validate_keycloak_token(
        signed_token(realm_groups=["platform-leads"]),
        expected_audiences={AUDIENCE},
    )
    assert claims["suggested_role"] == "admin"  # canonical, as stored
    assert claims["role"] == "project-admin"  # backend spelling for a claim
    assert claims["uid"] == "u-1"


@pytest.mark.asyncio
async def test_stock_groups_claim_behaves_identically(signed_token, mapped) -> None:
    claims = await jwt_validator.validate_keycloak_token(
        signed_token(groups=["contractors"]), expected_audiences={AUDIENCE}
    )
    assert claims["suggested_role"] == "viewer"
    assert claims["role"] == "viewer"


@pytest.mark.asyncio
async def test_keycloak_group_path_matches_on_its_leaf(signed_token, mapped) -> None:
    claims = await jwt_validator.validate_keycloak_token(
        signed_token(realm_groups=["/iacgenie/platform-leads"]),
        expected_audiences={AUDIENCE},
    )
    assert claims["role"] == "project-admin"


@pytest.mark.asyncio
async def test_unmapped_token_keeps_the_old_blanket_default(signed_token, mapped) -> None:
    claims = await jwt_validator.validate_keycloak_token(
        signed_token(realm_groups=["some-other-team"]), expected_audiences={AUDIENCE}
    )
    assert claims["suggested_role"] == ""
    assert claims["role"] == "member"


@pytest.mark.asyncio
async def test_a_real_realm_role_outranks_the_mapping(signed_token, mapped) -> None:
    claims = await jwt_validator.validate_keycloak_token(
        signed_token(realm_groups=["platform-leads"], realm_access={"roles": ["member"]}),
        expected_audiences={AUDIENCE},
    )
    assert claims["role"] == "member"
    # The hint is still published: it explains the group, not the decision.
    assert claims["suggested_role"] == "admin"


@pytest.mark.asyncio
async def test_custom_claim_name_is_honoured(signed_token, monkeypatch, mapped) -> None:
    monkeypatch.setenv(mapping.CLAIM_ENV_VAR, "realm_roles")
    claims = await jwt_validator.validate_keycloak_token(
        signed_token(realm_roles=["platform-leads"], groups=["contractors"]),
        expected_audiences={AUDIENCE},
    )
    assert claims["suggested_role"] == "admin"
    assert claims["role"] == "project-admin"


@pytest.mark.asyncio
async def test_disabled_subsystem_changes_nothing(signed_token, monkeypatch, mapped) -> None:
    monkeypatch.setenv(mapping.ENABLED_ENV_VAR, "false")
    claims = await jwt_validator.validate_keycloak_token(
        signed_token(realm_groups=["platform-leads"]), expected_audiences={AUDIENCE}
    )
    assert claims["suggested_role"] == ""
    assert claims["role"] == "member"


@pytest.mark.asyncio
async def test_a_broken_mapping_layer_never_blocks_a_valid_token(
    signed_token, monkeypatch
) -> None:
    def _explode(**kwargs: Any) -> Any:
        raise RuntimeError("relation idp_group_mappings does not exist")

    monkeypatch.setattr(mapping, "load_active_mappings", _explode)
    claims = await jwt_validator.validate_keycloak_token(
        signed_token(realm_groups=["platform-leads"]), expected_audiences={AUDIENCE}
    )
    assert claims["role"] == "member"
    assert claims["suggested_role"] == ""


# ===========================================================================
# 3. Untouched guarantees around the change
# ===========================================================================


@pytest.mark.asyncio
async def test_audience_validation_still_refuses(signed_token, mapped) -> None:
    from jose.exceptions import JWTClaimsError

    with pytest.raises(JWTClaimsError):
        await jwt_validator.validate_keycloak_token(
            signed_token(realm_groups=["platform-leads"]),
            expected_audiences={"some-other-service"},
        )


@pytest.mark.asyncio
async def test_expired_tokens_are_still_rejected(signed_token, mapped) -> None:
    from datetime import UTC, datetime, timedelta

    from jose.exceptions import ExpiredSignatureError

    stale = signed_token(
        realm_groups=["platform-leads"], exp=datetime.now(UTC) - timedelta(minutes=5)
    )
    with pytest.raises(ExpiredSignatureError):
        await jwt_validator.validate_keycloak_token(stale, expected_audiences={AUDIENCE})
