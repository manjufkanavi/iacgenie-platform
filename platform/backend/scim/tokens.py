# SPDX-License-Identifier: MPL-2.0
"""SCIM bearer credentials - issuance, authentication, revocation (P5.4).

WHAT A SCIM TOKEN IS
--------------------
One row in ``scim_tokens`` (migration 046): an ORG-SCOPED bearer credential an
administrator issues for their IdP connector ("okta-production", "entra-main").
It authenticates the CONNECTOR AS THE ORGANISATION - it is not a user session,
carries no JWT claims and never touches ``middleware/auth_middleware``. That
distinction is the whole reason this module exists separately from the platform's
JWT path (see :mod:`routers.scim`).

HASH AT REST, SHOWN ONCE
------------------------
Issuance returns the plaintext exactly once and stores ``SHA-256(plaintext)``.
Unsalted SHA-256 is deliberate and matches ``repositories/org_repository``'s
invite tokens: the secret is 256 bits of CSPRNG output, so there is no
dictionary surface, and an unsalted digest keeps the equality lookup indexed.
``token_hint`` keeps a few leading characters in the clear purely so an operator
can tell two rotated credentials apart; it is NOT a usable fragment.

REVOCATION IS A TIMESTAMP, NEVER A DELETE
-----------------------------------------
A revoked credential stays visible (with ``revoked_at``) so the audit trail can
explain WHO held access WHEN. Deleting the row would erase that evidence.

ISOLATION IS STRUCTURAL, NOT POLICY-DRIVEN
------------------------------------------
These tables carry no RLS policy (migration 046 documents why: the lookup must
answer "which org owns this token?" BEFORE any tenant context exists). The
guarantee therefore lives here: :meth:`authenticate` derives the org from the
VERIFIED token row and nothing else, and every downstream query in
:mod:`scim.provisioning` filters on that org id. A token can never address
another organisation because no code path lets a request nominate one.

BRUTE FORCE
-----------
Not throttled here - ``middleware.rate_limiting`` fronts the whole app, and
adding a second counter would fork the policy. 256-bit tokens make guessing
infeasible regardless; operators wanting tighter limits should tighten the
middleware.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text

from scim.constants import SCIM_TOKEN_BYTES, SCIM_TOKEN_PREFIX, TOKEN_HINT_CHARS
from scim.errors import ScimApiError, err_invalid_auth, err_store_unavailable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable without a database)
# ---------------------------------------------------------------------------


def generate_scim_token() -> str:
    """Fresh cryptographically-random plaintext credential."""
    return f"{SCIM_TOKEN_PREFIX}{secrets.token_urlsafe(SCIM_TOKEN_BYTES)}"


def hash_scim_token(plaintext: str) -> str:
    """SHA-256 hex digest persisted in ``scim_tokens.token_hash``."""
    return hashlib.sha256((plaintext or "").encode("utf-8")).hexdigest()


def token_hint(plaintext: str) -> str:
    """Non-secret identifying prefix (``iscim_AB12CD...``), safe to display."""
    value = (plaintext or "").strip()
    if not value:
        return ""
    return value[: len(SCIM_TOKEN_PREFIX) + TOKEN_HINT_CHARS]


def mask_token(plaintext: str) -> str:
    """Display form used in API responses/logs - the hint plus ellipsis."""
    hint = token_hint(plaintext)
    return f"{hint}…" if hint else ""


@dataclass(frozen=True)
class ScimPrincipal:
    """The authenticated SCIM caller: a connector speaking FOR one organisation."""

    org_id: str
    token_id: str
    token_name: str

    @property
    def actor_label(self) -> str:
        """Attribution string written into ``audit_logs.user_id``.

        Namespaces the actor (``scim:<token name>``) so an auditor can tell a
        human admin action from an IdP-driven one at a glance.
        """
        return f"scim:{self.token_name or self.token_id}"


# ---------------------------------------------------------------------------
# Views (never leak the digest)
# ---------------------------------------------------------------------------


def token_view(row: dict[str, Any]) -> dict[str, Any]:
    """Operator-facing projection of a ``scim_tokens`` row."""
    return {
        "id": str(row.get("id")),
        "name": row.get("name"),
        "token_hint": row.get("token_hint"),
        "created_by": str(row["created_by"]) if row.get("created_by") else None,
        "created_at": row.get("created_at"),
        "last_used_at": row.get("last_used_at"),
        "revoked": row.get("revoked_at") is not None,
    }


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class ScimTokenRepository:
    """CRUD over ``scim_tokens`` (admin-rate issuance, request-rate auth)."""

    def __init__(self, engine: Any = None) -> None:
        self._engine = engine

    @property
    def engine(self) -> Any:
        """Engine SHARED with the tenancy tables - one pool, not two.

        Mirrors ``IdpGroupMappingRepository.engine``: an injected engine (tests,
        co-located writers) wins, otherwise the org repository singleton supplies
        the pool.
        """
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

    # -- issuance ------------------------------------------------------------

    def issue(
        self,
        org_id: str,
        name: str,
        *,
        created_by: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Mint a credential; returns ``(stored_row, PLAINTEXT)``.

        The plaintext appears in the returned tuple EXACTLY ONCE. It is never
        stored, never logged and never reconstructible afterwards - losing it
        means rotating.

        Superseding semantics: a previously REVOKED credential with the same
        name is archived and a fresh row inserted; a still-LIVE one with the
        same name is refused (the partial unique index would reject it anyway,
        and a clear error beats an IntegrityError surfacing as a 500).
        """
        clean_name = (name or "").strip()
        if not clean_name:
            raise ScimApiError(400, "invalidValue", "SCIM token name is required.")
        if len(clean_name) > 255:
            raise ScimApiError(400, "invalidValue", "SCIM token name is too long.")

        live = [
            row
            for row in self.list_tokens(org_id, include_revoked=False)
            if str(row.get("name", "")).strip() == clean_name
        ]
        if live:
            raise ScimApiError(
                409,
                "uniqueness",
                f"A live SCIM token named {clean_name!r} already exists - revoke it "
                f"before issuing another.",
            )

        plaintext = generate_scim_token()
        rows = self._execute(
            """
            INSERT INTO scim_tokens (org_id, name, token_hash, token_hint, created_by)
            VALUES (:org_id, :name, :token_hash, :token_hint, :created_by)
            RETURNING *
            """,
            {
                "org_id": str(org_id),
                "name": clean_name,
                "token_hash": hash_scim_token(plaintext),
                "token_hint": token_hint(plaintext),
                "created_by": created_by,
            },
        )
        row = rows[0] if rows else {}
        return row, plaintext

    def list_tokens(
        self, org_id: str, *, include_revoked: bool = False
    ) -> list[dict[str, Any]]:
        clause = "" if include_revoked else "AND revoked_at IS NULL"
        sql = f"""
            SELECT * FROM scim_tokens
            WHERE org_id = :org_id {clause}
            ORDER BY created_at
        """
        return self._query(sql, {"org_id": str(org_id)})

    # -- authentication ------------------------------------------------------

    def find_by_plaintext(self, plaintext: str) -> dict[str, Any] | None:
        """Stored row for a presented credential, revoked ones excluded.

        A STORAGE failure is reported as 503, never as 401: "your token is bad"
        and "I cannot check" are different facts and deserve different alarms.
        """
        if not plaintext:
            return None
        sql = """
            SELECT * FROM scim_tokens
            WHERE token_hash = :token_hash AND revoked_at IS NULL
        """
        try:
            rows = self._query(sql, {"token_hash": hash_scim_token(plaintext)})
        except ScimApiError:
            raise
        except Exception as exc:  # every driver error here means "cannot check"
            logger.error("scim: credential lookup failed: %s", exc)
            raise err_store_unavailable() from exc
        return rows[0] if rows else None

    def authenticate(self, plaintext: str) -> ScimPrincipal:
        """Credential -> principal, or a 401 ``invalidAuth`` refusal.

        Unknown, malformed and revoked credentials are INDISTINGUISHABLE to the
        caller: telling them apart would be an enumeration oracle.
        """
        row = self.find_by_plaintext(plaintext)
        if row is None:
            logger.warning("scim: rejected an unknown/revoked bearer token")
            raise err_invalid_auth()
        return ScimPrincipal(
            org_id=str(row["org_id"]),
            token_id=str(row["id"]),
            token_name=str(row.get("name") or ""),
        )

    def touch(self, token_id: str) -> None:
        """Stamp ``last_used_at`` - best effort, never fatal to the request."""
        try:
            self._execute(
                "UPDATE scim_tokens SET last_used_at = NOW() WHERE id = :id",
                {"id": str(token_id)},
            )
        except Exception as exc:  # noqa: BLE001 - telemetry must not break auth
            logger.debug("scim: could not stamp last_used_at: %s", exc)

    # -- revocation ----------------------------------------------------------

    def revoke(self, org_id: str, token_id: str) -> bool:
        """Stamp ``revoked_at``; ``False`` when absent or already revoked.

        The ``org_id`` predicate is the isolation guarantee: a token id from
        another organisation simply does not match.
        """
        sql = """
            UPDATE scim_tokens SET revoked_at = NOW()
            WHERE id = :id AND org_id = :org_id AND revoked_at IS NULL
        """
        with self.engine.begin() as connection:
            result = connection.execute(
                text(sql), {"id": str(token_id), "org_id": str(org_id)}
            )
        return bool(result.rowcount)
