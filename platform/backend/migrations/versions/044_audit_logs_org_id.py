# SPDX-License-Identifier: MPL-2.0
"""Org-scoping column for ``audit_logs`` (F8.8).

Revision ID: 044

Revises: 043

NUMBERING NOTE
--------------
Alembic links by ID, not by numeral. ``044`` was chosen as ``max(existing)+1``
AT AUTHORING TIME (``alembic heads`` reported ``043`` - the F8.2 RLS revision)
and ``down_revision`` points at that ACTUAL head. If a parallel workstream
lands above 043 meanwhile, re-chain this file rather than renaming it.

WHY THIS REVISION EXISTS
------------------------
Revision 042 classified ``audit_logs`` as DEFERRED to F8.8 by explicit
decision: auditing is the one subsystem that must keep answering questions
about rows whose org is unknown, and retrofitting it needed a documented
legacy-visibility rule (below). This revision delivers exactly that:

* ``org_id UUID`` (NULLABLE) + ``ix_audit_logs_org_id`` - same shape every
  other tenant table received in 042.
* A best-effort backfill using the SAME attribution heuristics 042 codified:
  the org owning the row's RESOURCE when the resource id resolves to a
  project, else the actor's DEFAULT-org membership (oldest membership,
  project-owning org preferred - the 041-minted default org wins for the
  pre-tenancy install base).
* Rows that resist both heuristics STAY NULL, on purpose. Deleting them
  would destroy history; forcing a guessed org would fabricate attribution.

LEGACY-NULL VISIBILITY RULE (normative - asserted by
``tests/test_audit_org_scoping.py``)
------------------------------------------------------------------------------
Rows with ``org_id IS NULL`` are visible ONLY to platform operators
(``platform-admin`` / recognised operator spellings, cf.
``services.permissions.is_platform_operator``). Org-scoped readers filter on
``org_id = <current org>``, which excludes NULLs - the same fail-closed
answer RLS gives when no ``app.current_org_id`` is set (043). Rationale: an
unattributed row predates tenancy or came from an installation-global
subsystem (licensing, auth); showing it inside a random tenant would leak
the existence of cross-org events, while operators - who already span orgs
by definition - keep the full forensic picture.

RLS POLICY - DELIBERATE OPS FOLLOW-UP
------------------------------------------------------------------------------
``audit_logs`` intentionally does NOT get a FORCE ROW LEVEL SECURITY policy
here. Unlike the tenant tables, the audit stream is read CROSS-CUTTINGLY by
operators during incidents; flipping FORCE on it without an agreed
break-glass story (who reads NULL-org rows, how an operator session declares
intent, how export jobs authenticate) would blind incident response the day
it matters. The dialect mechanics are proven (043) and trivially reusable -
this is a POLICY decision, not a technical gap. Tracked as an ops follow-up;
the moment the runbook lands, one ``CREATE POLICY tenant_isolation ...``
statement (predicates identical to 043) closes it.
"""

from __future__ import annotations

import logging
from typing import Any

from alembic import op
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

logger = logging.getLogger(__name__)

# revision identifiers
revision = "044"
down_revision = "043"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_audit_logs_org_id"


def _bind() -> Any:
    return op.get_bind()


def _table_exists(name: str) -> bool:
    return sa_inspect(_bind()).has_table(name)


def _org_of_resource(resource_expr: str) -> str:
    """Org owning the audited RESOURCE when the resource id is a project id.

    ``audit_logs.resource_id`` is a loose VARCHAR (sometimes ``org:user``,
    sometimes an unrelated entity id); the join simply misses for those and
    the COALESCE falls through to the actor heuristic. Misses are the common
    case, not an error.
    """
    return f"(SELECT pj.org_id FROM projects pj WHERE pj.id = {resource_expr})"


def _org_of_user(user_expr: str) -> str:
    """Actor's DEFAULT org - byte-for-byte the 042 attribution preference.

    Org that owns the user's projects first, then the OLDEST membership (the
    041-minted default org for the pre-tenancy base), then the org id itself
    so replays are deterministic.
    """
    return f"""(
            SELECT om.org_id
            FROM org_memberships om
            WHERE om.user_id = {user_expr}
            ORDER BY (EXISTS (
                        SELECT 1 FROM projects pj
                        WHERE pj.user_id = om.user_id AND pj.org_id = om.org_id
                     )) DESC,
                     om.created_at ASC,
                     om.org_id ASC
            LIMIT 1
        )"""


def upgrade() -> None:
    if not _table_exists("audit_logs"):
        # Cannot happen on any migrated database (0001 creates it); degrade
        # loudly rather than explode mid-upgrade on exotic installs.
        logger.warning("audit_logs: table absent - nothing to scope")
        return

    op.execute(
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS org_id UUID;"
    )
    op.execute(f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON audit_logs (org_id);")

    # Attribution legs degrade independently: a database missing the tenancy
    # tables (pre-F8.1 fork) still gains the column; it just stays un-filled.
    legs: list[str] = []
    if _table_exists("projects"):
        legs.append(_org_of_resource("tgt.resource_id"))
    if _table_exists("org_memberships"):
        legs.append(_org_of_user("tgt.user_id"))
    if not legs:
        logger.warning(
            "audit_logs: no attribution sources present - legacy rows left NULL"
        )
        return
    expression = legs[0] if len(legs) == 1 else f"COALESCE({', '.join(legs)})"
    op.execute(
        f"UPDATE audit_logs tgt SET org_id = {expression} "
        "WHERE tgt.org_id IS NULL;"
    )
    remaining = _bind().execute(
        text("SELECT COUNT(*) FROM audit_logs WHERE org_id IS NULL")
    ).scalar()
    logger.info(
        "audit_logs: org_id backfilled; %s legacy row(s) remain NULL "
        "(platform-admin-visible per the documented rule)",
        remaining,
    )


def downgrade() -> None:
    if not _table_exists("audit_logs"):
        return
    op.execute(f"DROP INDEX IF EXISTS {INDEX_NAME};")
    op.execute("ALTER TABLE audit_logs DROP COLUMN IF EXISTS org_id;")
