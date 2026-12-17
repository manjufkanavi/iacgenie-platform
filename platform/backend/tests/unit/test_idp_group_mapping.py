# SPDX-License-Identifier: MPL-2.0
"""F8.7 IdP group -> role mapping: resolver, matcher, DAO guards, migration chain.

Three properties are pinned here, in the order they matter:

1. MATCHING - which claim names are read (``realm_groups`` AND ``groups`` by
   default, configurable for realms that spell it differently), how Keycloak
   group PATHS relate to the leaf an operator types, and which row wins when a
   token carries several groups.
2. AUTHORIZATION TRUTH - a mapped group is a SUGGESTION. ``services.permissions``
   still ranks an override and a membership ABOVE any token-derived value, so
   the mapping can never promote somebody the app DB has already decided about.
3. FAIL-SOFT - an unmigrated install, a switched-off subsystem or a dying pool
   yields "no suggestion"; the login path must not inherit a 500.

Everything runs WITHOUT a database: the DAO's SQL is inspected through a fake
connection (shape + parameters), its validation is checked before any engine is
touched, and the resolver is fed literal mapping rows.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_idp_group_mapping.py -q
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import services.permissions as perms  # noqa: E402
from services import idp_group_mapping as mapping  # noqa: E402

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
CARD_REVISION = "045"
CARD_PARENT = "044"

ROW_LEADS = {"id": "r1", "idp_group": "platform-leads", "role": "admin", "enabled": True}
ROW_VIEWERS = {"id": "r2", "idp_group": "contractors", "role": "viewer", "enabled": True}
ROW_ENGINEERS = {"id": "r3", "idp_group": "/iacgenie/engineering", "role": "member", "enabled": True}
ROW_PARKED = {"id": "r4", "idp_group": "retired-team", "role": "owner", "enabled": False}
ROW_GARBAGE = {"id": "r5", "idp_group": "hand-edited", "role": "superuser", "enabled": True}


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch):
    """Hermetic: no leftover cache/cooldown/env from another module."""
    mapping.clear_cache()
    for var in (mapping.CLAIM_ENV_VAR, mapping.ENABLED_ENV_VAR):
        monkeypatch.delenv(var, raising=False)
    yield
    mapping.clear_cache()


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeMappingDao:
    """Stand-in for :class:`IdpGroupMappingRepository` (records every visit)."""

    def __init__(self, rows: list[dict[str, Any]] | None = None, explode: bool = False) -> None:
        self.rows = rows if rows is not None else [ROW_LEADS, ROW_VIEWERS]
        self.explode = explode
        self.calls: list[str] = []

    def list_mappings(self, *, include_disabled: bool = True) -> list[dict[str, Any]]:
        self.calls.append("list")
        if self.explode:
            raise RuntimeError("relation idp_group_mappings does not exist")
        return [dict(row) for row in self.rows]


class RecordingEngine:
    """Captures the SQL the DAO issues; returns canned rows for RETURNING."""

    def __init__(self, select_rows: list[dict[str, Any]] | None = None) -> None:
        self.select_rows = select_rows or []
        self.statements: list[dict[str, Any]] = []

    def connect(self):
        engine = self

        class _Connection:
            def __enter__(self):
                return self

            def __exit__(self, *_args) -> bool:
                return False

            def execute(self, statement: Any, params: dict[str, Any] | None = None):
                engine.statements.append({"sql": str(statement), "params": dict(params or {})})
                return _Result(engine.select_rows)

        return _Connection()

    def begin(self):
        engine = self

        class _Transaction:
            def __enter__(self):
                return engine.connect().__enter__()

            def __exit__(self, *_args) -> bool:
                return False

        return _Transaction()


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.returns_rows = True
        self.rowcount = len(rows)

    def mappings(self):
        return list(self._rows)


# ===========================================================================
# 1. Claim extraction - the name-variance caution, made concrete
# ===========================================================================


def test_defaults_consult_realm_groups_then_groups() -> None:
    assert mapping.DEFAULT_GROUP_CLAIMS == ("realm_groups", "groups")
    assert mapping.configured_group_claims() == ("realm_groups", "groups")


def test_realm_groups_claim_is_read() -> None:
    groups = mapping.extract_token_groups({"realm_groups": ["platform-leads"]})
    assert groups == ["platform-leads"]


def test_stock_groups_claim_is_read_too() -> None:
    assert mapping.extract_token_groups({"groups": ["contractors"]}) == ["contractors"]


def test_both_claims_merge_without_duplicates() -> None:
    claims = {"realm_groups": ["leads", "shared"], "groups": ["shared", "others"]}
    assert mapping.extract_token_groups(claims) == ["leads", "shared", "others"]


def test_comma_separated_string_value_is_split() -> None:
    # Some realms serialize the mapper output into one string.
    assert mapping.extract_token_groups({"groups": "leads, viewers"}) == ["leads", "viewers"]


def test_absent_claims_yield_nothing() -> None:
    assert mapping.extract_token_groups({"sub": "u1", "email": "a@b.c"}) == []
    assert mapping.extract_token_groups(None) == []
    assert mapping.extract_token_groups({}) == []


def test_nested_claim_path_is_supportable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(mapping.CLAIM_ENV_VAR, "realm_access.groups")
    claims = {"realm_access": {"groups": ["nested-team"], "roles": ["x"]}}
    assert mapping.extract_token_groups(claims) == ["nested-team"]


def test_foreign_claim_name_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    """``realm_roles``-style spellings work by CONFIG, not by widening defaults."""
    monkeypatch.setenv(mapping.CLAIM_ENV_VAR, "realm_roles")
    claims = {"realm_roles": ["platformadmin"], "groups": ["ignored"]}
    assert mapping.extract_token_groups(claims) == ["platformadmin"]


def test_blank_claim_configuration_falls_back_to_the_defaults() -> None:
    import os

    os.environ[mapping.CLAIM_ENV_VAR] = " , "
    try:
        assert mapping.configured_group_claims() == mapping.DEFAULT_GROUP_CLAIMS
    finally:
        del os.environ[mapping.CLAIM_ENV_VAR]


# ===========================================================================
# 2. Matching rules
# ===========================================================================


def test_single_group_match_returns_its_role() -> None:
    outcome = mapping.resolve_role_for_groups(["platform-leads"], [ROW_LEADS, ROW_VIEWERS])
    assert outcome is not None
    assert (outcome.role, outcome.group) == ("admin", "platform-leads")


def test_absent_group_yields_no_suggestion() -> None:
    assert mapping.resolve_role_for_groups(["nobody-here"], [ROW_LEADS, ROW_VIEWERS]) is None
    assert mapping.resolve_role_for_groups([], [ROW_LEADS]) is None
    assert mapping.resolve_role_for_groups(["leads"], []) is None


def test_multiple_groups_resolve_to_the_strongest_configured_role() -> None:
    outcome = mapping.resolve_role_for_groups(
        ["contractors", "platform-leads"], [ROW_VIEWERS, ROW_LEADS]
    )
    assert outcome is not None
    assert outcome.role == "admin"
    assert set(outcome.matched) == {"contractors", "platform-leads"}


def test_precedence_holds_regardless_of_input_order() -> None:
    forward = mapping.resolve_role_for_groups(["contractors", "platform-leads"], [ROW_VIEWERS, ROW_LEADS])
    backward = mapping.resolve_role_for_groups(["platform-leads", "contractors"], [ROW_LEADS, ROW_VIEWERS])
    assert forward is not None and backward is not None
    assert forward.role == backward.role == "admin"


def test_equal_rank_ties_break_alphabetically_so_workers_agree() -> None:
    rows = [
        {"idp_group": "zebra-team", "role": "member", "enabled": True},
        {"idp_group": "alpha-team", "role": "member", "enabled": True},
    ]
    outcome = mapping.resolve_role_for_groups(["zebra-team", "alpha-team"], rows)
    assert outcome is not None
    assert outcome.group == "alpha-team"


def test_keycloak_group_paths_match_on_leaf_as_well_as_full_path() -> None:
    by_path = mapping.resolve_role_for_groups(["/iacgenie/engineering"], [ROW_ENGINEERS])
    by_leaf = mapping.resolve_role_for_groups(["engineering"], [ROW_ENGINEERS])
    assert by_path is not None and by_path.role == "member"
    assert by_leaf is not None and by_leaf.role == "member"


def test_case_difference_does_not_defeat_the_mapping() -> None:
    outcome = mapping.resolve_role_for_groups(["Platform-Leads"], [ROW_LEADS])
    assert outcome is not None
    assert outcome.role == "admin"


def test_disabled_row_contributes_nothing() -> None:
    assert mapping.resolve_role_for_groups(["retired-team"], [ROW_PARKED]) is None


def test_hand_edited_unknown_role_is_ignored_not_trusted() -> None:
    # A row edited straight in SQL must never smuggle an unknown role into authZ.
    assert mapping.resolve_role_for_groups(["hand-edited"], [ROW_GARBAGE]) is None


# ===========================================================================
# 3. The suggestion API - caching, short-circuits and fail-soft behaviour
# ===========================================================================


def test_suggestion_is_none_when_the_subsystem_is_switched_off(monkeypatch) -> None:
    monkeypatch.setenv(mapping.ENABLED_ENV_VAR, "false")
    dao = FakeMappingDao()
    assert mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=dao) is None
    assert dao.calls == []  # no DB contact at all


def test_tokens_without_group_claims_never_touch_the_database() -> None:
    dao = FakeMappingDao()
    assert mapping.extract_suggested_role({"sub": "u1", "email": "a@b.c"}, repository=dao) is None
    assert dao.calls == []


def test_suggestion_surfaces_the_matched_row() -> None:
    dao = FakeMappingDao([ROW_LEADS])
    outcome = mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=dao)
    assert outcome is not None
    assert outcome.role == "admin"
    assert mapping.suggest_role_for_claims({"groups": ["platform-leads"]}, repository=dao) == "admin"


def test_snapshot_is_cached_and_clear_cache_forces_a_reload() -> None:
    dao = FakeMappingDao([ROW_LEADS])
    mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=dao)
    mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=dao)
    assert len(dao.calls) == 1  # second call served from the snapshot
    mapping.clear_cache()
    mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=dao)
    assert len(dao.calls) == 2


def test_force_refresh_bypasses_the_snapshot() -> None:
    dao = FakeMappingDao([ROW_LEADS])
    mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=dao)
    mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=dao, force_refresh=True)
    assert len(dao.calls) == 2


def test_unmigrated_database_degrades_to_no_suggestion_and_cools_down() -> None:
    dao = FakeMappingDao(explode=True)
    assert mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=dao) is None
    # The cooldown means a missing table is not queried on every request.
    healthy = FakeMappingDao([ROW_LEADS])
    assert mapping.extract_suggested_role({"realm_groups": ["platform-leads"]}, repository=healthy) is None
    assert healthy.calls == []
    mapping.clear_cache()


# ===========================================================================
# 4. THE invariant: the app DB outranks the suggestion
# ===========================================================================


class FakeOrgRepository:
    """Mirror of ``tests/unit/test_permissions.py``'s double (three methods)."""

    def __init__(self, *, membership=None, overrides=None) -> None:
        self._membership = membership
        self._overrides = overrides or []

    def list_user_overrides(self, user_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self._overrides]

    def get_membership(self, org_id: str, user_id: str) -> dict[str, Any] | None:
        return dict(self._membership) if self._membership else None


ORG = "org-alpha"
PROJECT = "proj-42"


def _token_with_suggestion(uid: str, group: str, dao: FakeMappingDao) -> dict[str, Any]:
    """Claims as ``middleware.jwt_validator`` would publish them post-validation.

    The mapping only ever fills the role GAP, so a token with no realm/client
    role ends up carrying the suggested role - exactly the shape that must NOT
    be allowed to overwrite a decision already recorded in the app DB.
    """
    suggested = mapping.extract_suggested_role({"realm_groups": [group]}, repository=dao)
    assert suggested is not None
    # ``backend_role`` because the value lands in a token-shaped claim.
    return {"uid": uid, "email": f"{uid}@example.com", "role": suggested.backend_role}


def test_membership_outranks_the_mapped_group_suggestion() -> None:
    mapping.clear_cache()
    token = _token_with_suggestion("u-newcomer", "platform-leads", FakeMappingDao([ROW_LEADS]))
    assert token["role"] == "project-admin"  # the suggestion DID fire (backend spelling)
    repo = FakeOrgRepository(membership={"org_id": ORG, "user_id": "u-newcomer", "role": "viewer"})
    evidence = perms.resolve_effective_role(token, org_id=ORG, repository=repo)
    assert evidence.role == "viewer"  # ... and the DB still decided
    assert evidence.source == perms.SOURCE_MEMBERSHIP


def test_override_outranks_the_mapped_group_suggestion() -> None:
    mapping.clear_cache()
    token = _token_with_suggestion("u-demeroted", "platform-leads", FakeMappingDao([ROW_LEADS]))
    repo = FakeOrgRepository(
        membership={"org_id": ORG, "user_id": "u-demeroted", "role": "member"},
        overrides=[{"project_id": PROJECT, "role": "viewer"}],
    )
    evidence = perms.resolve_effective_role(
        token, project_id=PROJECT, org_id=ORG, repository=repo
    )
    assert evidence.role == "viewer"
    assert evidence.source == perms.SOURCE_OVERRIDE


def test_suggestion_is_used_only_when_the_db_has_no_opinion() -> None:
    mapping.clear_cache()
    token = _token_with_suggestion("u-outsider", "platform-leads", FakeMappingDao([ROW_LEADS]))
    evidence = perms.resolve_effective_role(token, org_id=ORG, repository=FakeOrgRepository())
    assert evidence.role == "admin"
    assert evidence.source == perms.SOURCE_JWT


def test_canonical_storage_translates_to_the_token_vocabulary_losslessly() -> None:
    """The sharp edge: canonical ``admin`` is LEGACY ``owner`` on the token side.

    Publishing the stored spelling into a token claim would hand every mapped
    group-holder operator powers; ``MappedRole.backend_role`` is the translation
    that keeps the two vocabularies apart, and it must round-trip.
    """
    for canonical in mapping.MAPPABLE_ROLES:
        presented = mapping.MappedRole(role=canonical, group="g").backend_role
        assert perms.to_canonical_role(presented) == canonical, canonical


# ===========================================================================
# 5. DAO guards (validation happens BEFORE any engine is touched)
# ===========================================================================


def test_role_vocabulary_mirrors_the_migration_check_constraint() -> None:
    assert mapping.MAPPABLE_ROLES == ("owner", "admin", "member", "viewer")
    ddl = (MIGRATIONS_DIR / f"{CARD_REVISION}_idp_group_mappings.py").read_text(encoding="utf-8")
    for role in mapping.MAPPABLE_ROLES:
        assert f"'{role}'" in ddl


def test_bad_inputs_are_refused_before_the_database_is_consulted() -> None:
    dao = mapping.IdpGroupMappingRepository.__new__(mapping.IdpGroupMappingRepository)
    with pytest.raises(mapping.InvalidMappingRoleError):
        dao.upsert_mapping("platform-leads", "superuser")
    with pytest.raises(mapping.InvalidGroupNameError):
        dao.upsert_mapping("   ", "admin")
    with pytest.raises(mapping.InvalidGroupNameError):
        dao.upsert_mapping("g" * (mapping.GROUP_NAME_MAX_LENGTH + 1), "admin")
    with pytest.raises(mapping.IdpGroupMappingError):
        dao.upsert_mapping("platform-leads", "admin", note="n" * (mapping.NOTE_MAX_LENGTH + 1))


def test_upsert_updates_an_existing_equivalent_row_instead_of_duplying() -> None:
    engine = RecordingEngine(select_rows=[{"id": "r1", "idp_group": "Platform-Leads", "role": "viewer"}])
    dao = mapping.IdpGroupMappingRepository(engine=engine)
    dao._query = lambda sql, params=None: [dict(ROW_LEADS)]  # existing row, different casing
    row = dao.upsert_mapping("platform-leads", "viewer", enabled=False, note="parked")
    assert row["role"] == "viewer"
    kinds = [stmt["sql"].strip().split()[0].upper() for stmt in engine.statements]
    assert kinds == ["UPDATE"]  # no second row for the same group
    assert engine.statements[-1]["params"]["enabled"] is False


def test_upsert_inserts_when_the_group_is_new() -> None:
    engine = RecordingEngine(select_rows=[{"id": "r9", "idp_group": "brand-new", "role": "member"}])
    dao = mapping.IdpGroupMappingRepository(engine=engine)
    dao._query = lambda sql, params=None: []
    row = dao.upsert_mapping("brand-new", "member")
    assert row["id"] == "r9"
    assert "INSERT INTO idp_group_mappings" in engine.statements[-1]["sql"]


# ===========================================================================
# 6. Migration chain hygiene (alembic walks LINKS, not numerals)
# ===========================================================================


def _revision_literals(path: Path) -> tuple[str | None, str | None]:
    """Scalar ``revision`` / ``down_revision`` literals (parser copied from
    ``tests/unit/test_drift_migration_chain.py`` - the oldest legacy files
    annotate them, ``revision: str = "001_create_oauth_tables"``)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    revision = down_revision = None
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        if not isinstance(target, ast.Name) or target.id not in {"revision", "down_revision"}:
            continue
        literal = value.value if isinstance(value, ast.Constant) else None
        if target.id == "revision":
            revision = literal
        else:
            down_revision = literal
    return revision, down_revision


def _graph() -> dict[str, str | None]:
    """``{revision: down_revision}`` for every numbered migration file."""
    graph: dict[str, str | None] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, down_revision = _revision_literals(path)
        if revision:
            graph[revision] = down_revision
    return graph


def test_card_revision_chains_onto_the_actual_previous_head() -> None:
    path = MIGRATIONS_DIR / f"{CARD_REVISION}_idp_group_mappings.py"
    revision, down_revision = _revision_literals(path)
    assert revision == CARD_REVISION == path.stem.split("_")[0]
    assert down_revision == CARD_PARENT


def test_the_ddl_is_idempotent_and_closes_the_role_vocabulary() -> None:
    """Replays must converge, and a role outside the ladder must not be storable."""
    text = (MIGRATIONS_DIR / f"{CARD_REVISION}_idp_group_mappings.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS idp_group_mappings" in text
    assert "CREATE INDEX IF NOT EXISTS ix_idp_group_mappings_role" in text
    assert "DROP TABLE IF EXISTS idp_group_mappings;" in text
    # Column widths the Python validators mirror.
    assert "VARCHAR(255)" in text and "VARCHAR(500)" in text


#: The expected GRAPH TIP. This card's own revision is 045; successors chain
#: above it (046 = SCIM provisioning tables, P5.4), so the fence names the tip
#: instead of assuming 045 stays latest. Bump the constant when a successor
#: lands - never loosen the check into "somewhere there is a head".
EXPECTED_HEAD = "055"  # bumped from 054 by T15 (remaining drift/remediation-lane timestamps TIMESTAMPTZ)


def test_graph_still_has_exactly_one_head() -> None:
    graph = _graph()
    children = {parent for parent in graph.values() if parent}
    heads = sorted(set(graph) - children)
    assert heads == [EXPECTED_HEAD], f"unexpected heads: {heads}"
    assert CARD_REVISION in graph
