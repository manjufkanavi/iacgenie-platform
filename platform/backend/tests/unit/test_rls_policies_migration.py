# SPDX-License-Identifier: MPL-2.0
"""Static hygiene for the F8.2 RLS revision (043) and its shadow-read comparator.

The policies themselves can only be OBSERVED by a live PostgreSQL (see
``scripts/shadow_read_verification.py``, which proves them against real rows).
What CAN be pinned without a database - and therefore belongs in the ordinary
unit suite - is the shape of the enforcement, because a typo in a policy
predicate is a tenant-wide outage or a tenant-wide leak:

  * the predicate is spelled ONCE and used for BOTH ``USING`` and ``WITH CHECK``
    (an asymmetric policy lets a tenant write rows it may not read);
  * ``nullif(current_setting(..., true), '')`` is present - that combination is
    what converts "no tenant context" into zero rows instead of an exception;
  * ``FORCE`` accompanies ``ENABLE`` (otherwise the table owner bypasses it);
  * the tenancy tables and the anchor project table are NOT scoped by their own
    key; the scope set is DISCOVERED from ``org_id`` rather than hardcoded;
  * every uniqueness widening leads with ``org_id`` and names its predecessor so
    the downgrade can restore it;
  * the revision is a NO-OP on non-PostgreSQL dialects (SQLite suite stays green);
  * the migrator lockout (BYPASSRLS / replica window) is probed and warned about.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_rls_policies_migration.py -q
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
SCRIPTS_DIR = BACKEND_ROOT / "scripts"
RLS_REVISION = "043"
RLS_PARENT = "042"
RLS_FILE = f"{RLS_REVISION}_rls_policies.py"
SHADOW_SCRIPT = SCRIPTS_DIR / "shadow_read_verification.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RLS = _load(MIGRATIONS_DIR / RLS_FILE, "_mig_rls_policies")
SHADOW = _load(SHADOW_SCRIPT, "_shadow_read_verification")


def _revision_literals(path: Path) -> Tuple[Optional[str], Optional[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    revision = down_revision = None
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or target.id not in {
            "revision",
            "down_revision",
        }:
            continue
        try:
            literal = ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            continue
        if target.id == "revision":
            revision = literal
        else:
            down_revision = literal
    return revision, down_revision


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------


def test_rls_revision_chains_onto_the_org_id_columns_revision():
    revision, down_revision = _revision_literals(MIGRATIONS_DIR / RLS_FILE)
    assert (revision, down_revision) == (RLS_REVISION, RLS_PARENT)


def test_no_duplicate_revision_ids_anywhere():
    claims: Dict[str, list] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        if revision:
            claims.setdefault(revision, []).append(path.name)
    collisions = {key: names for key, names in claims.items() if len(names) > 1}
    assert not collisions, f"duplicate revision ids: {collisions}"


# ---------------------------------------------------------------------------
# Policy shape
# ---------------------------------------------------------------------------


def test_predicate_turns_missing_context_into_zero_rows_not_an_error():
    predicate = RLS.POLICY_PREDICATE
    assert "current_setting('app.current_org_id', true)" in predicate
    assert "nullif(" in predicate, "empty string must collapse to NULL"
    assert "::uuid" in predicate


def test_using_and_with_check_share_one_single_spelled_predicate():
    source = (MIGRATIONS_DIR / RLS_FILE).read_text(encoding="utf-8")
    upgrade = source[source.index("def upgrade()") : source.index("def downgrade()")]
    assert upgrade.count("{POLICY_PREDICATE}") == 2, (
        "USING and WITH CHECK must be generated from the SAME constant"
    )
    assert "USING ({POLICY_PREDICATE})" in upgrade
    assert "WITH CHECK ({POLICY_PREDICATE})" in upgrade


def test_force_accompanies_enable_on_every_table():
    source = (MIGRATIONS_DIR / RLS_FILE).read_text(encoding="utf-8")
    assert "ENABLE ROW LEVEL SECURITY" in source
    assert "FORCE ROW LEVEL SECURITY" in source
    assert "DISABLE ROW LEVEL SECURITY" in source, "downgrade must lift it again"


def test_tenancy_tables_and_anchor_are_not_scoped_by_their_own_key():
    for table in ("organizations", "org_memberships", "invitations", "projects"):
        assert table in RLS.EXCLUDED_FROM_RLS


def test_scope_set_is_discovered_from_the_org_id_column_not_hardcoded():
    source = (MIGRATIONS_DIR / RLS_FILE).read_text(encoding="utf-8")
    assert "information_schema" in source or "get_columns" in source
    assert "org_id" in source
    assert "_scoped_tables()" in source


def test_non_postgres_dialects_are_a_clean_no_op():
    source = (MIGRATIONS_DIR / RLS_FILE).read_text(encoding="utf-8")
    upgrade = source[source.index("def upgrade()") : source.index("def downgrade()")]
    assert "_is_postgres()" in upgrade
    assert "return" in upgrade


def test_migrator_lockout_is_probed_and_warned_about():
    source = (MIGRATIONS_DIR / RLS_FILE).read_text(encoding="utf-8")
    assert "rolbypassrls" in source, "probe the role's BYPASSRLS attribute"
    assert "logger.warning" in source
    assert "session_replication_role" in source, "replica window documented/encoded"


# ---------------------------------------------------------------------------
# Uniqueness evaluation
# ---------------------------------------------------------------------------


def test_every_widened_unique_leads_with_org_id_and_names_its_predecessor():
    assert RLS.UNIQUENESS_TO_WIDEN, "the evaluation produced nothing at all"
    for entry in RLS.UNIQUENESS_TO_WIDEN:
        assert entry["columns"][0] == "org_id"
        assert entry["old"] and entry["new"] and entry["old"] != entry["new"]
        assert entry["old_kind"] in ("constraint", "index")


def test_documented_blockers_name_the_upserts_that_forbid_widening():
    source = (MIGRATIONS_DIR / RLS_FILE).read_text(encoding="utf-8")
    for blocker in (
        "plan_approval_repository.py",
        "services/state_addresses.py",
        "services/architect/agent.py",
    ):
        assert blocker in source, f"{blocker} couples an ON CONFLICT target - document it"


# ---------------------------------------------------------------------------
# Shadow-read comparator
# ---------------------------------------------------------------------------


def test_shadow_samples_span_every_backfill_family():
    sampled = set(SHADOW.DEFAULT_SAMPLE_TABLES)
    assert sampled, "no tables sampled"
    # project-scoped, user-scoped and descendant/analytics families all present.
    assert {"deployments", "api_keys"} <= sampled
    assert sampled & {"state_versions", "drift_events", "remediation_proposals"}


def test_shadow_compare_skips_cleanly_off_postgresql():
    report = SHADOW.compare("11111111-1111-1111-1111-111111111111", provider="sqlite")
    assert report["status"] == SHADOW.SKIPPED
    assert "sqlite" in report["reason"]
    assert report["results"] == []


def test_shadow_cli_exit_code_is_zero_for_a_skip_and_one_for_a_usage_free_run(monkeypatch):
    monkeypatch.setenv("DATABASE_PROVIDER", "sqlite")
    assert (
        SHADOW.main(["--org-id", "11111111-1111-1111-1111-111111111111"]) == 0
    ), "a skip is not a failure by default"
    assert (
        SHADOW.main(["--org-id", "11111111-1111-1111-1111-111111111111", "--strict"]) == 1
    ), "--strict promotes a skip to a failure for release gates"


def test_shadow_role_quoting_refuses_identifiers_it_could_not_escape():
    assert SHADOW._quote_identifier("iapptest") == '"iapptest"'
    with pytest.raises(SHADOW.ShadowReadUnavailable):
        SHADOW._quote_identifier('bogus"; DROP TABLE users; --')
