# SPDX-License-Identifier: MPL-2.0
"""Drift-event correlation keys: component_id + target_refs (card P4.1).

Revision ID: 059

Revises: 058

WHY THESE COLUMNS EXIST
-----------------------
Drift ran as two isolated lanes with no cross-source linkage: a MIXED stack
(OpenTofu provisioning + Ansible/Chef/Puppet configuration) produced an infra
event (``resource_address = aws_instance.web``) and a config event
(``resource_address = /etc/nginx/nginx.conf``) that nothing could join. These
two NULLABLE columns give Layer B events their correlation keys so the unified,
component-grouped inbox (P4.2) can group and annotate them:

* ``drift_events.component_id`` VARCHAR - which CM component of the composite
  spec a config-drift event belongs to. NULL for every legacy row AND for every
  Layer A (tofu) event: correlation is Layer-B-only by card scope.
* ``drift_events.target_refs`` JSONB - the canonical host mapping

      {"aws_instance.web": ["52.10.0.10", "web-2.example.com"]}

  i.e. JSON OBJECT base-resource-address -> concrete host identities (routable
  address when present, else hostname), snapshot at CONFIGURE time. The KEY is
  the declared selector normalized to its base address (trailing bracket suffix
  stripped, same rule the resolver applies); the VALUE joins against Layer A's
  ``resource_address`` so P4.2 can say "config drift caused by infra drift".

HONESTY RULE: unresolvable selectors are omitted; a run with nothing derivable
leaves BOTH columns NULL. Correlation is never invented, and event emission
never requires it.

WHY A PARTIAL INDEX (WHERE component_id IS NOT NULL)
----------------------------------------------------
The column is NULL for every legacy row and every Layer A row, while P4.2's
inbox groups by equality (``WHERE component_id = ...``) - exactly the query a
partial btree serves, without indexing millions of NULLs on an append-only
table. ``target_refs`` deliberately gets NO index: no query pattern exists yet
(containment queries are P4.2+), and a GIN now would be speculative
write-amplification.

SHAPE follows 057/058: plain SQL for PostgreSQL 15 with ``ADD COLUMN IF NOT
EXISTS`` (replay-safe) and reverse-ordered ``DROP`` on downgrade, so the
revision is fully reversible. Nullable, NO default, NO NOT NULL: old rows read
NULL and nothing is rewritten. Soft references by house style (017/021/023/
034/038): joins are analytical, never policed by the DB.
"""

from alembic import op

# revision identifiers
revision = "059"
down_revision = "058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Which CM component this event correlates to. NULL = not derivable (or
    # Layer A): a MEANINGFUL state, not missing data.
    op.execute("ALTER TABLE drift_events ADD COLUMN IF NOT EXISTS component_id VARCHAR;")

    # Canonical {base_resource_address: [host identities]} mapping, snapshot at
    # CONFIGURE time. NULL = nothing was derivable; never invented.
    op.execute("ALTER TABLE drift_events ADD COLUMN IF NOT EXISTS target_refs JSONB;")

    # Partial on purpose - see module docstring: NULL-heavy column, equality-only
    # query pattern (P4.2 inbox grouping).
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_drift_events_component "
        "ON drift_events (component_id) WHERE component_id IS NOT NULL;"
    )


def downgrade() -> None:
    # Fully reversible: dropping the columns discards the correlation
    # enrichment, which is inherent to reverting this card. Index first, then
    # columns (reverse order).
    op.execute("DROP INDEX IF EXISTS idx_drift_events_component")
    op.execute("ALTER TABLE drift_events DROP COLUMN IF EXISTS target_refs")
    op.execute("ALTER TABLE drift_events DROP COLUMN IF EXISTS component_id")
