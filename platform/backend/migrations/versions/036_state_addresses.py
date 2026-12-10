# SPDX-License-Identifier: MPL-2.0
"""``state_addresses``: tofu address <-> cloud identity <-> CM node (F2.6).

Revision ID: 035

Revises: 034

WHY THIS TABLE EXISTS
---------------------
Two halves of the platform already speak about the same infrastructure in two
different languages. The OpenTofu state calls things ``aws_instance.web[0]``;
AWS calls the very same object ``i-0abc123`` /
``arn:aws:ec2:...:instance/i-0abc123``; configuration management calls it
whatever its tags named it. Until now NOTHING translated between them:
:mod:`services.cm_inventory` reads only the ``outputs`` block, and
``drift_events.resource_address`` (migration 034) is a bare string that carries
no cloud id, no ARN and no CM node - so a drift event could say "something
changed at ``aws_instance.web[0]``" and stop there.

This table is the dictionary. One row per ``(workspace_id, resource_address)``
maps the state's OWN address to whatever identity the state itself disclosed:
``cloud_id`` (the provider's ``id`` attribute), ``arn`` when the provider
published one, and ``cm_node`` when a tag or name attribute gave a node name.
Consumers land later - F2.7 (CM drift), F2.8 (Drift Inbox) and F2.9 (Layer-B
shadow-infrastructure correlation) all read it instead of re-parsing state.

WHAT MAKES A ROW HONEST
-----------------------
* ``cloud_id`` and ``arn`` are NULLABLE and stay NULL. Plenty of providers and
  plenty of resources genuinely carry no ARN, and a placeholder such as
  ``""`` or ``"unknown"`` would be indistinguishable from a real value forever
  after. NULL means "the state did not disclose one" - the same posture
  :mod:`services.cm_inventory` takes about addresses and users.
* ``cm_node`` is DERIVED, never invented: a tag ``Name`` or a name-ish
  attribute, or NULL. Synthesising a node name from the resource address would
  manufacture configuration-management targets that nobody chose, and a
  converge aimed at a fabricated node is worse than no converge.
* ``cm_node_source`` ('derived'|'manual') is what makes overriding safe. A
  human correction stamped ``manual`` SURVIVES every subsequent refresh; the
  extractor only ever rewrites rows it still believes it understands. Without
  this column, re-extracting state would silently erase an operator's judgement.
* ``details`` is TEXT holding SMALL evidence (reachable addresses, the tag Name
  that justified ``cm_node``, the provider ref, the schema version). Evidence,
  not a state dump: the state file remains the authority and stays on disk.
* ``first_seen`` / ``last_seen`` make staleness OBSERVABLE. Addresses that
  disappear from the newest extraction are KEPT with an ageing ``last_seen``
  rather than deleted - the same philosophy as the drift ledger in 034: removal
  destroys the history that explains why an address stopped correlating.

SOFT LINKS, AGAIN
-----------------
No foreign key to ``projects`` (whose id ``project_id`` echoes), none to
``drift_events`` although the correlation query joins them constantly, and none
to any CM table. Reasons are the ones 021/023/034 already document: joins here
are ANALYTICAL, rows are rewritten by an extractor that must never fail because
of referential policing, and a mapping row is useful even when the project it
was attributed to has since gone.

SHAPE follows 034: plain SQL for PostgreSQL 15, ``CREATE TABLE IF NOT EXISTS``
so the revision replays harmlessly, ``IF NOT EXISTS`` indexes, application-generated VARCHAR ids, TIMESTAMP moments, TEXT for JSON payloads.

NUMBERING NOTE (verified at implementation time, as WORKSPACE-CONVENTIONS.md demands)
------------------------------------------------------------------------------------
``git ls-files migrations/versions`` showed ``034_drift_events`` as the highest
COMMITTED revision and the single graph head, and ``035`` was unclaimed, so this
revision takes ``036`` and chains onto ``035`` (F6.4 import_adoptions won the committed numeral first; see its docstring). Alembic walks LINKS, not
numerals: if a parallel workstream lands above this one, or withdraws 034 before
merge, re-point ``down_revision`` at whatever head actually replaces it. Links,
not numerals.

NUMBER DISCLOSURE (checked again immediately before finishing this card)
-----------------------------------------------------------------------
An UNCOMMITTED sibling draft (``035_import_adoptions.py``, F6.4, task t_*) now
also declares ``035``. While both sit in the tree, three
``*_migration_chain`` tests rightly fail on the duplicate - deleting EITHER file
makes them pass again, which is how the collision was diagnosed. This revision
holds the numeral because WORKSPACE-CONVENTIONS.md is unambiguous that the
numerator follows the highest COMMITTED revision and that uncommitted drafts
reusing a numeral MUST be renumbered before committing; a draft stacking above
this one takes the next free numeral (``036``, chaining onto ``035`` here).
Renumbering THIS file instead is a two-line change (``revision`` + filename) plus
one constant in ``tests/unit/test_state_addresses_migration_chain.py`` - say the
word and it moves. Whoever lands last relinks; links, not numerals.
"""

from alembic import op

# revision identifiers
revision = "036"
# Chains onto the TIP PRESENT ON THE TREE when this was authored: 034_drift_events
# (F2.5), verified by listing the committed versions directory and walking the
# down_revision links. If that head moves, THIS link moves with it - alembic
# resolves parents by id, never by filename order. See the NUMBERING NOTE above.
down_revision = "035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # state_addresses - the address/identity dictionary (F2.6)
    # --------------------------------------------------------------
    # One row per (workspace_id, resource_address). Column order mirrors the
    # UPSERT in services/state_addresses.refresh_workspace_mappings so a row's
    # life can be followed without hopping between files.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS state_addresses (
            id               VARCHAR NOT NULL,
            workspace_id     VARCHAR NOT NULL,
            project_id       VARCHAR,
            resource_address VARCHAR NOT NULL,
            resource_type    VARCHAR,
            cloud_id         VARCHAR,
            arn              VARCHAR,
            cm_node          VARCHAR,
            cm_node_source   VARCHAR NOT NULL DEFAULT 'derived'
                             CHECK (cm_node_source IN ('derived', 'manual')),
            details          TEXT,
            first_seen       TIMESTAMP NOT NULL,
            last_seen        TIMESTAMP NOT NULL,
            created_at       TIMESTAMP NOT NULL,
            updated_at       TIMESTAMP NOT NULL,
            PRIMARY KEY (id)
        );
        """
    )

    # THE identity constraint, expressed as an index: the extractor upserts on
    # this pair (ON CONFLICT (workspace_id, resource_address)), and one sandbox
    # describing one address twice would make every correlation ambiguous.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uniq_state_addresses_ws_addr "
        "ON state_addresses (workspace_id, resource_address);"
    )

    # The inbound read: "which address owns THIS cloud object?" - the direction
    # F2.9's AWS Config events and F7.x remediation proposals need.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_state_addresses_cloud "
        "ON state_addresses (cloud_id);"
    )

    # The outbound read: "which addresses does THIS CM node manage?" - F2.7's
    # drift comparison and the inventory views hang off it.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_state_addresses_cm_node "
        "ON state_addresses (cm_node);"
    )

    # The scoping read: "everything belonging to this project". Nullable column,
    # deliberately indexed anyway - most sandboxes ARE attributed, and the NULL
    # minority is exactly the population an operator hunts for.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_state_addresses_project "
        "ON state_addresses (project_id);"
    )


def downgrade() -> None:
    # Discards the mapping - and with it every MANUAL cm_node override, which is
    # the one piece of information in this table no extractor can regenerate.
    # The state FILES survive (they belong to the sandboxes), so a later refresh
    # rebuilds every derived row; only the human corrections are lost. Indexes
    # are dropped explicitly for readability even though the table drop would
    # take them along (ordering mirrors migrations 021/023/034).
    op.execute("DROP INDEX IF EXISTS idx_state_addresses_project;")
    op.execute("DROP INDEX IF EXISTS idx_state_addresses_cm_node;")
    op.execute("DROP INDEX IF EXISTS idx_state_addresses_cloud;")
    op.execute("DROP INDEX IF EXISTS uniq_state_addresses_ws_addr;")
    op.execute("DROP TABLE IF EXISTS state_addresses;")
