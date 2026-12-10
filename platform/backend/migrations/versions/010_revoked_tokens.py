# SPDX-License-Identifier: MPL-2.0
"""Materialize the revoked_tokens table

Revision ID: 010

Revises: 009

The access-token revocation list lives in ``revoked_tokens`` and is expected
by ``utils/token_revocation.py`` (``_PostgresRevocationStore``). Until now the
table was only created lazily at runtime by ``_ensure_table``, which meant a
freshly migrated database had no revocation list until somebody happened to
call into the auth stack (and no guarantee the lazy path ran at all, e.g. when
the adapter was not yet initialised).

Creating it here makes the schema explicit and reviewable. Columns, types and
the expiry index deliberately mirror ``_ensure_table`` byte-for-byte in
semantics so the runtime ``CREATE TABLE IF NOT EXISTS`` / ``CREATE INDEX IF NOT
EXISTS`` pair stays a harmless no-op afterwards:

    jti         TEXT PRIMARY KEY
    user_id     TEXT NOT NULL
    expires_at  TIMESTAMP WITH TIME ZONE NOT NULL   (cleanup watermark)
    created_at  TIMESTAMP WITH TIME ZONE DEFAULT NOW()

Entries are pruned periodically via ``DELETE ... WHERE expires_at <= NOW()``,
which is why ``idx_revoked_tokens_expires`` exists.

"""

from alembic import op


# revision identifiers
revision = "010"
down_revision = "009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Same definition _PostgresRevocationStore._ensure_table() applies at runtime.
    op.execute("""
        CREATE TABLE IF NOT EXISTS revoked_tokens (
            jti TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """)

    # Supports the periodic purge of expired revocations.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_revoked_tokens_expires "
        "ON revoked_tokens (expires_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS revoked_tokens")
