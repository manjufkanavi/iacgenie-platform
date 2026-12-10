# SPDX-License-Identifier: MPL-2.0
"""Text-SQL repository for the F8.1 org tenancy schema.

Owns access to ``organizations``, ``org_memberships``, ``invitations`` and
``project_role_overrides`` (schema: migration ``041_org_tenancy_schema``).
Organisations are the authorization source of truth for the platform while
Keycloak remains authentication-only (EVOLUTION PLAN §F8 design 1).

Invitation model
----------------
An invite is an expiring, single-use email link. Only the SHA-256 hash of
the link token is persisted (``token_hash``); the plaintext token is returned
exactly once from :meth:`OrgRepository.create_invitation` and travels solely
inside the invite email (smtp2go wiring lands with F8.5). Acceptance is
transactional: the invitation row is locked, validated (unknown / expired /
already-consumed / revoked / email-mismatch all refuse), the membership is
UPSERTED without demoting an existing stronger role, and only then is the
invitation stamped ``accepted_at``.

Implemented with parameterised :func:`sqlalchemy.text` SQL rather than ORM
models, mirroring :mod:`repositories.plan_approval_repository`, so no
declarative mappings (and their import-time side effects) are dragged along.
"""

import hashlib
import logging
import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import create_engine, text

logger = logging.getLogger(__name__)

#: Ordered role vocabulary shared by memberships, invitations and overrides.
ORG_ROLES: tuple[str, ...] = ("owner", "admin", "member", "viewer")

#: Plaintext invite tokens are ``secrets.token_urlsafe(INVITE_TOKEN_BYTES)``;
#: 32 bytes => 256 bits of entropy, comfortably beyond guessing range.
INVITE_TOKEN_BYTES = 32

#: Invitations expire after this many days unless overridden (F8 design 4).
DEFAULT_INVITE_TTL_DAYS = 7


class OrgRepositoryError(Exception):
    """Base error for org repository operations."""


class InvalidRoleError(OrgRepositoryError):
    """Raised when a role outside :data:`ORG_ROLES` is supplied."""


class InviteError(OrgRepositoryError):
    """Raised when an invitation cannot be redeemed.

    ``code`` distinguishes the refusal reason: ``invalid_token``,
    ``expired``, ``already_accepted``, ``revoked``, ``email_mismatch``.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ----------------------------------------------------------------------
# Pure helpers (unit-testable without a database)
# ----------------------------------------------------------------------

def normalize_email(email: str) -> str:
    """Canonical form used for storage and comparisons: trimmed + lowered."""
    return (email or "").strip().lower()


def generate_invite_token() -> str:
    """Fresh cryptographically-random plaintext invite token."""
    return secrets.token_urlsafe(INVITE_TOKEN_BYTES)


def hash_invite_token(plaintext: str) -> str:
    """SHA-256 hex digest stored in ``invitations.token_hash``.

    Plain (unsalted) SHA-256 is deliberate: the input is 256 bits of CSPRNG
    output, so there is no dictionary attack surface, and an unsalted digest
    keeps equality lookups indexed on ``token_hash``.
    """
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def _require_valid_role(role: str) -> str:
    if role not in ORG_ROLES:
        raise InvalidRoleError(
            f"role must be one of {ORG_ROLES}, got {role!r}"
        )
    return role


def _get_engine() -> Any:
    """Create engine from database settings (mirrors plan_approval_repository)."""
    from config.database import get_database_settings

    settings = get_database_settings()
    if settings.provider == "postgres":
        url = settings.postgres_async_url.replace(
            "postgresql+asyncpg://", "postgresql://"
        )
    else:
        url = f"sqlite:///{settings.SQLITE_PATH}"
    return create_engine(url, echo=False)


class OrgRepository:
    """DAO for the F8.1 tenancy tables (organisations / memberships / invites)."""

    def __init__(self, engine: Any | None = None) -> None:
        self._engine = engine if engine is not None else _get_engine()

    @property
    def engine(self) -> Any:
        """The underlying engine - for co-located writers sharing this schema.

        Added for F8.5: ``routers/orgs.py`` writes inline ``audit_logs`` rows
        (until F8.8 centralises auditing) through the SAME engine the
        repository uses, instead of standing up a second pool.
        """
        return self._engine

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _query(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> "list[dict[str, Any]]":
        """Run a read-only statement, returning rows as plain dictionaries."""
        try:
            with self._engine.connect() as connection:
                result = connection.execute(text(sql), params or {})
                return [dict(row) for row in result.mappings()]
        except Exception:
            logger.exception("Org repository query failed")
            raise

    def _execute(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> tuple["list[dict[str, Any]]", int]:
        """Run a write statement in a transaction.

        Returns ``(returned_rows, rowcount)``; rows are populated for
        statements carrying a ``RETURNING`` clause.
        """
        try:
            with self._engine.begin() as connection:
                result = connection.execute(text(sql), params or {})
                rows = (
                    [dict(row) for row in result.mappings()]
                    if result.returns_rows
                    else []
                )
                return rows, result.rowcount
        except Exception:
            logger.exception("Org repository mutation failed")
            raise

    # ------------------------------------------------------------------
    # Organisations
    # ------------------------------------------------------------------

    def create_organization(
        self, name: str, slug: str, plan: str = "free"
    ) -> dict[str, Any]:
        """Create an organisation; returns the stored row."""
        slug = (slug or "").strip().lower()
        if not name or not slug:
            raise ValueError("organisation name and slug are required")
        sql = """
            INSERT INTO organizations (name, slug, plan)
            VALUES (:name, :slug, :plan)
            RETURNING *
        """
        rows, _rc = self._execute(sql, {"name": name, "slug": slug, "plan": plan})
        return rows[0] if rows else {}

    def get_organization(self, org_id: str) -> dict[str, Any] | None:
        sql = "SELECT * FROM organizations WHERE id = CAST(:org_id AS uuid)"
        rows = self._query(sql, {"org_id": str(org_id)})
        return rows[0] if rows else None

    def get_organization_by_slug(self, slug: str) -> dict[str, Any] | None:
        sql = "SELECT * FROM organizations WHERE slug = :slug"
        rows = self._query(sql, {"slug": (slug or "").strip().lower()})
        return rows[0] if rows else None

    def get_default_organization(self) -> dict[str, Any] | None:
        """The backfilled pre-tenancy organisation (slug ``default``)."""
        return self.get_organization_by_slug("default")

    def list_user_organizations(self, user_id: str) -> "list[dict[str, Any]]":
        """Organisations ``user_id`` belongs to, each annotated with their role.

        Added for F8.5 (``GET /api/orgs`` lists the caller's orgs for the
        org-switcher); mirrors :meth:`list_user_overrides` in spirit.
        """
        sql = """
            SELECT o.*, m.role AS member_role
            FROM organizations o
            JOIN org_memberships m ON m.org_id = o.id
            WHERE m.user_id = :user_id
            ORDER BY o.created_at
        """
        return self._query(sql, {"user_id": str(user_id)})

    # ------------------------------------------------------------------
    # Account directory (support surface for SCIM provisioning, P5.4)
    # ------------------------------------------------------------------

    def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        """The platform account for ``email`` (case-insensitive), or ``None``.

        SCIM joiner-leaver needs exactly one question answered - "has this
        address EVER signed up?" - because an admitted SCIM user becomes an
        ``org_memberships`` row while an unknown one becomes a pending
        ``invitations`` row (F8.5 semantics). Read-only and deliberately narrow
        (three columns): it is reached from an unauthenticated-ish device path
        and must never drag password material along.
        """
        sql = """
            SELECT id, email, name
            FROM users
            WHERE LOWER(email) = LOWER(:email)
        """
        rows = self._query(sql, {"email": normalize_email(email)})
        return rows[0] if rows else None

    def rename_user(self, user_id: str, display_name: str) -> bool:
        """Set the account's DISPLAY name; ``False`` when no such account.

        Used by SCIM ``PUT``/``PATCH`` on ``name`` (the platform keeps one
        display column, so given/family arrive pre-joined by the caller).
        Cosmetic only - it never touches credentials, roles or SSO identity.
        """
        cleaned = (display_name or "").strip()
        if not cleaned:
            return False
        sql = "UPDATE users SET name = :name WHERE id = :user_id"
        _rows, rowcount = self._execute(sql, {"name": cleaned, "user_id": str(user_id)})
        return bool(rowcount)

    # ------------------------------------------------------------------
    # Memberships
    # ------------------------------------------------------------------

    def list_members(self, org_id: str) -> "list[dict[str, Any]]":
        sql = """
            SELECT m.*, u.email AS user_email, u.name AS user_name
            FROM org_memberships m
            JOIN users u ON u.id = m.user_id
            WHERE m.org_id = CAST(:org_id AS uuid)
            ORDER BY m.created_at
        """
        return self._query(sql, {"org_id": str(org_id)})

    def get_membership(self, org_id: str, user_id: str) -> dict[str, Any] | None:
        sql = """
            SELECT * FROM org_memberships
            WHERE org_id = CAST(:org_id AS uuid) AND user_id = :user_id
        """
        rows = self._query(sql, {"org_id": str(org_id), "user_id": user_id})
        return rows[0] if rows else None

    def upsert_member(
        self, org_id: str, user_id: str, role: str = "member"
    ) -> dict[str, Any]:
        """Add a member or CHANGE their role; returns the stored row."""
        _require_valid_role(role)
        sql = """
            INSERT INTO org_memberships (org_id, user_id, role)
            VALUES (CAST(:org_id AS uuid), :user_id, :role)
            ON CONFLICT (org_id, user_id) DO UPDATE SET role = EXCLUDED.role
            RETURNING *
        """
        rows, _rc = self._execute(
            sql, {"org_id": str(org_id), "user_id": user_id, "role": role}
        )
        return rows[0] if rows else {}

    def remove_member(self, org_id: str, user_id: str) -> bool:
        sql = """
            DELETE FROM org_memberships
            WHERE org_id = CAST(:org_id AS uuid) AND user_id = :user_id
        """
        _rows, rowcount = self._execute(
            sql, {"org_id": str(org_id), "user_id": user_id}
        )
        return bool(rowcount)

    # ------------------------------------------------------------------
    # Invitations
    # ------------------------------------------------------------------

    def create_invitation(
        self,
        org_id: str,
        email: str,
        role: str = "member",
        invited_by: str | None = None,
        project_id: str | None = None,
        ttl_days: int = DEFAULT_INVITE_TTL_DAYS,
    ) -> dict[str, Any]:
        """Issue an invite; returns the row PLUS the plaintext ``invite_token``.

        The plaintext token appears in the returned dict exactly once (it is
        never stored nor logged) and must travel only inside the invite
        email. Re-issuing for the same org+email while a pending invite
        exists REPLACES it (new token, fresh expiry) — this doubles as the
        "resend" operation; consumed/revoked history is preserved.
        """
        _require_valid_role(role)
        email_norm = normalize_email(email)
        if "@" not in email_norm:
            raise ValueError(f"invalid invite email: {email!r}")
        if ttl_days <= 0:
            raise ValueError("ttl_days must be positive")

        plaintext = generate_invite_token()
        token_digest = hash_invite_token(plaintext)
        sql = """
            INSERT INTO invitations (
                org_id, project_id, email, role, token_hash, invited_by, expires_at
            ) VALUES (
                CAST(:org_id AS uuid), :project_id, :email, :role,
                :token_hash, :invited_by,
                NOW() + MAKE_INTERVAL(days := :ttl_days)
            )
            ON CONFLICT (org_id, email) WHERE accepted_at IS NULL AND revoked_at IS NULL
            DO UPDATE SET
                project_id = EXCLUDED.project_id,
                role = EXCLUDED.role,
                token_hash = EXCLUDED.token_hash,
                invited_by = EXCLUDED.invited_by,
                expires_at = EXCLUDED.expires_at,
                created_at = NOW()
            RETURNING *
        """
        rows, _rc = self._execute(
            sql,
            {
                "org_id": str(org_id),
                "project_id": project_id,
                "email": email_norm,
                "role": role,
                "token_hash": token_digest,
                "invited_by": invited_by,
                "ttl_days": int(ttl_days),
            },
        )
        row = rows[0] if rows else {}
        row["invite_token"] = plaintext
        return row

    def get_invitation(self, invitation_id: str) -> dict[str, Any] | None:
        sql = "SELECT * FROM invitations WHERE id = CAST(:id AS uuid)"
        rows = self._query(sql, {"id": str(invitation_id)})
        return rows[0] if rows else None

    def find_invitation_by_token(self, plaintext: str) -> dict[str, Any] | None:
        """Look up an invitation by its PLAINTEXT token (hashed server-side)."""
        sql = "SELECT * FROM invitations WHERE token_hash = :token_hash"
        rows = self._query(sql, {"token_hash": hash_invite_token(plaintext)})
        return rows[0] if rows else None

    def list_invitations(
        self, org_id: str, include_consumed: bool = False
    ) -> "list[dict[str, Any]]":
        predicate = "" if include_consumed else (
            "AND accepted_at IS NULL AND revoked_at IS NULL"
        )
        sql = f"""
            SELECT * FROM invitations
            WHERE org_id = CAST(:org_id AS uuid) {predicate}
            ORDER BY created_at DESC
        """
        return self._query(sql, {"org_id": str(org_id)})

    def revoke_invitation(self, invitation_id: str) -> bool:
        """Stamp ``revoked_at`` on a still-pending invite; True when revoked."""
        sql = """
            UPDATE invitations SET revoked_at = NOW()
            WHERE id = CAST(:id AS uuid)
              AND accepted_at IS NULL AND revoked_at IS NULL
        """
        _rows, rowcount = self._execute(sql, {"id": str(invitation_id)})
        return bool(rowcount)

    def accept_invitation(
        self, plaintext: str, user_id: str, email: str | None = None
    ) -> dict[str, Any]:
        """Redeem an invite token; returns the granted membership row.

        Validation is fail-closed: unknown token, expiry, prior consumption,
        revocation and (when ``email`` is supplied) address mismatch all
        raise :class:`InviteError` with a distinguishing ``code``. An
        already-member user is NOT demoted — the existing membership stands
        and the invite is simply consumed.
        """
        token_digest = hash_invite_token(plaintext)
        try:
            with self._engine.begin() as connection:
                lock_sql = """
                    SELECT * FROM invitations
                    WHERE token_hash = :token_hash
                    FOR UPDATE
                """
                row = connection.execute(
                    text(lock_sql), {"token_hash": token_digest}
                ).mappings().first()
                if row is None:
                    raise InviteError("invalid_token", "Invitation not found")
                row = dict(row)

                now = datetime.now(UTC)
                expires_at = row["expires_at"]
                if isinstance(expires_at, datetime) and expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=UTC)
                if row["accepted_at"] is not None:
                    raise InviteError("already_accepted", "Invitation already used")
                if row["revoked_at"] is not None:
                    raise InviteError("revoked", "Invitation was revoked")
                if expires_at is not None and expires_at < now:
                    raise InviteError("expired", "Invitation has expired")
                if email is not None and normalize_email(email) != row["email"]:
                    raise InviteError(
                        "email_mismatch",
                        "Invitation was issued for a different email address",
                    )

                # Membership upsert that never demotes an existing member.
                membership = connection.execute(
                    text("""
                        INSERT INTO org_memberships (org_id, user_id, role)
                        VALUES (CAST(:org_id AS uuid), :user_id, :role)
                        ON CONFLICT (org_id, user_id) DO NOTHING
                        RETURNING *
                    """),
                    {
                        "org_id": str(row["org_id"]),
                        "user_id": user_id,
                        "role": row["role"],
                    },
                ).mappings().first()
                if membership is None:
                    existing = connection.execute(
                        text("""
                            SELECT * FROM org_memberships
                            WHERE org_id = CAST(:org_id AS uuid)
                              AND user_id = :user_id
                        """),
                        {"org_id": str(row["org_id"]), "user_id": user_id},
                    ).mappings().first()
                    membership = dict(existing) if existing is not None else {}

                # Conditional stamp (F8.5 hardening): even though the row is
                # already locked FOR UPDATE and validated above, repeating the
                # full single-use predicate HERE keeps the redemption race-safe
                # by construction - a concurrent acceptor/revoke/expiry can
                # never double-consume, whatever the lock regime evolves into.
                connection.execute(
                    text("""
                        UPDATE invitations SET accepted_at = NOW()
                        WHERE id = CAST(:id AS uuid)
                          AND accepted_at IS NULL
                          AND revoked_at IS NULL
                          AND (expires_at IS NULL OR expires_at > NOW())
                    """),
                    {"id": str(row["id"])},
                )
                return dict(membership)
        except InviteError:
            raise
        except Exception:
            logger.exception("Invitation acceptance failed")
            raise

    # ------------------------------------------------------------------
    # Project role overrides
    # ------------------------------------------------------------------

    def set_project_override(
        self,
        user_id: str,
        project_id: str,
        role: str,
        granted_by: str | None = None,
    ) -> dict[str, Any]:
        """Grant (or replace) a per-project role override; returns the row."""
        _require_valid_role(role)
        sql = """
            INSERT INTO project_role_overrides (user_id, project_id, role, granted_by)
            VALUES (:user_id, :project_id, :role, :granted_by)
            ON CONFLICT (user_id, project_id) DO UPDATE SET
                role = EXCLUDED.role, granted_by = EXCLUDED.granted_by
            RETURNING *
        """
        rows, _rc = self._execute(
            sql,
            {
                "user_id": user_id,
                "project_id": project_id,
                "role": role,
                "granted_by": granted_by,
            },
        )
        return rows[0] if rows else {}

    def list_project_overrides(self, project_id: str) -> "list[dict[str, Any]]":
        sql = """
            SELECT o.*, u.email AS user_email
            FROM project_role_overrides o
            JOIN users u ON u.id = o.user_id
            WHERE o.project_id = :project_id
            ORDER BY o.created_at
        """
        return self._query(sql, {"project_id": project_id})

    def list_org_overrides(
        self, org_id: str, project_id: str | None = None
    ) -> "list[dict[str, Any]]":
        """Overrides granted on projects OF THIS organisation (F8.5 admin view).

        ``project_role_overrides`` has no org_id of its own - the owning org is
        reached through ``projects.org_id`` (populated by migrations 041/042).
        Optionally narrows to a single project.
        """
        clause = "AND o.project_id = :project_id" if project_id else ""
        sql = f"""
            SELECT o.*, u.email AS user_email, o.project_id AS override_project_id
            FROM project_role_overrides o
            JOIN users u ON u.id = o.user_id
            JOIN projects p ON p.id = o.project_id
            WHERE p.org_id = CAST(:org_id AS uuid) {clause}
            ORDER BY o.created_at
        """
        params: dict[str, Any] = {"org_id": str(org_id)}
        if project_id:
            params["project_id"] = project_id
        return self._query(sql, params)

    def project_belongs_to_org(self, project_id: str, org_id: str) -> bool:
        """True when the project exists and hangs off ``org_id`` (F8.5 guard:
        overrides may only be granted inside the organisation being managed)."""
        sql = """
            SELECT 1 FROM projects
            WHERE id = :project_id AND org_id = CAST(:org_id AS uuid)
        """
        return bool(self._query(sql, {"project_id": project_id, "org_id": str(org_id)}))

    def list_user_overrides(self, user_id: str) -> "list[dict[str, Any]]":
        sql = "SELECT * FROM project_role_overrides WHERE user_id = :user_id"
        return self._query(sql, {"user_id": user_id})

    def remove_project_override(self, user_id: str, project_id: str) -> bool:
        sql = """
            DELETE FROM project_role_overrides
            WHERE user_id = :user_id AND project_id = :project_id
        """
        _rows, rowcount = self._execute(
            sql, {"user_id": user_id, "project_id": project_id}
        )
        return bool(rowcount)


# ----------------------------------------------------------------------
# Module-level singleton
# ----------------------------------------------------------------------

_org_repository: OrgRepository | None = None


def get_org_repository() -> OrgRepository:
    """Get (or create) the global org repository singleton."""
    global _org_repository
    if _org_repository is None:
        _org_repository = OrgRepository()
    return _org_repository
