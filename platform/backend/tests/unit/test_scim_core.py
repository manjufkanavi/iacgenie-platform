# SPDX-License-Identifier: MPL-2.0
"""P5.4 SCIM core-unit tests: wire format, filter grammar, credentials, migration.

Pure-python territory - no HTTP, no database, no mail. The endpoint behaviour
lives in ``tests/test_scim_api.py``; what is pinned HERE is the machinery those
tests lean on, because a subtle defect in a URN, a paging clamp or a hash would
otherwise surface as an obscure connector complaint months later.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_scim_core.py -q
"""

from __future__ import annotations

import ast
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from scim import constants
from scim.errors import (
    ERR_NOT_FOUND,
    ScimApiError,
    err_invalid_filter,
    err_not_found,
    err_uniqueness,
    error_body,
)
from scim.filters import (
    matches_filter,
    parse_filter,
    values_extractor,
)
from scim.protocol import (
    GROUP_SCHEMA_URI,
    LIST_RESPONSE_SCHEMA_URI,
    USER_SCHEMA_URI,
    as_boolean,
    clamp_paging,
    list_response,
    slice_page,
    to_iso,
    user_resource,
)
from scim.provisioning import (
    payload_email,
    payload_groups,
    payload_members,
    payload_name,
    payload_role,
)
from scim.tokens import (
    ScimPrincipal,
    ScimTokenRepository,
    generate_scim_token,
    hash_scim_token,
    mask_token,
    token_hint,
    token_view,
)

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
MIGRATION_FILE = "046_scim_provisioning.py"


# ===========================================================================
# Constants + kill switch
# ===========================================================================


def test_schema_urns_are_the_rfc_spellings():
    assert USER_SCHEMA_URI == "urn:ietf:params:scim:schemas:core:2.0:User"
    assert GROUP_SCHEMA_URI == "urn:ietf:params:scim:schemas:core:2.0:Group"
    assert LIST_RESPONSE_SCHEMA_URI == "urn:ietf:params:scim:api:messages:2.0:ListResponse"


def test_kill_switch_defaults_on_and_reads_common_negations(monkeypatch):
    monkeypatch.delenv(constants.ENABLED_ENV_VAR, raising=False)
    assert constants.scim_enabled() is True
    for spelling in ("false", "0", "OFF", "no"):
        monkeypatch.setenv(constants.ENABLED_ENV_VAR, spelling)
        assert constants.scim_enabled() is False
    for spelling in ("true", "1", "yes"):
        monkeypatch.setenv(constants.ENABLED_ENV_VAR, spelling)
        assert constants.scim_enabled() is True


def test_owner_is_not_assignable_through_scim():
    assert "owner" not in constants.SCIM_ASSIGNABLE_ROLES


# ===========================================================================
# Protocol: time, booleans, paging, resources
# ===========================================================================


def test_to_iso_handles_every_shape_the_platform_produces():
    aware = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert to_iso(aware) == "2026-01-02T03:04:05Z"
    assert to_iso(aware.replace(tzinfo=None)) == "2026-01-02T03:04:05Z"
    assert to_iso("2026-01-02T03:04:05Z") == "2026-01-02T03:04:05Z"
    assert to_iso(None) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(True, True), ("true", True), ("TRUE", True), (1, True), ("on", True),
     (False, False), ("false", False), ("0", False), ("off", False), (0, False)],
)
def test_as_boolean_coerces_connector_variants(raw, expected):
    assert as_boolean(raw) is expected


def test_as_boolean_absent_means_the_caller_s_choice():
    assert as_boolean(None) is True
    assert as_boolean(None, default=False) is False


def test_paging_clamps_junk_and_caps_runaways():
    assert clamp_paging(None, None) == (1, constants.DEFAULT_PAGE_SIZE)
    assert clamp_paging("garbage", "garbage") == (1, constants.DEFAULT_PAGE_SIZE)
    assert clamp_paging(-5, 10) == (1, 10)
    assert clamp_paging(3, 100000) == (3, constants.MAX_PAGE_SIZE)


def test_slice_page_is_one_based_and_bounds_safe():
    items = list(range(10))
    assert slice_page(items, 1, 3) == [0, 1, 2]
    assert slice_page(items, 9, 5) == [8, 9]
    assert slice_page(items, 99, 5) == []


def test_list_response_reports_the_requested_window_not_this_pages_length():
    payload = list_response([{"a": 1}], total_results=42, start_index=3, items_per_page=10)
    assert payload["schemas"] == [LIST_RESPONSE_SCHEMA_URI]
    assert payload["totalResults"] == 42
    assert payload["itemsPerPage"] == 10
    assert payload["startIndex"] == 3
    assert len(payload["Resources"]) == 1


def test_user_resource_carries_schema_id_and_absolute_meta_location():
    resource = user_resource(
        resource_id="u-1",
        user_name="ada@example.com",
        given_name="Ada",
        family_name="Lovelace",
        active=True,
        groups=[{"value": "g-1", "display": "Engineering"}],
        created=datetime(2026, 1, 2, tzinfo=UTC),
        role="admin",
    )
    assert resource["schemas"] == [USER_SCHEMA_URI]
    assert resource["id"] == "u-1"
    assert resource["userName"] == "ada@example.com"
    assert resource["name"] == {"givenName": "Ada", "familyName": "Lovelace"}
    assert resource["role"] == "admin"
    assert resource["meta"]["resourceType"] == "User"
    assert resource["meta"]["location"] == "/scim/v2/Users/u-1"
    assert resource["meta"]["created"].startswith("2026-01-02")


# ===========================================================================
# Errors
# ===========================================================================


def test_error_helpers_pair_the_right_status_with_the_type():
    assert err_uniqueness("dup").status_code == 409
    assert err_not_found("User", "x").status_code == 404
    assert err_invalid_filter("bad").status_code == 400
    assert ScimApiError(418, "unsupported", "tea").status_code == 418


def test_error_body_matches_the_rfc_envelope():
    body = error_body("nope", status_code=404, scim_type=ERR_NOT_FOUND)
    assert body["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
    assert body["status"] == "404"
    assert body["scimType"] == ERR_NOT_FOUND
    assert body["detail"] == "nope"


# ===========================================================================
# Filter grammar
# ===========================================================================


USER_RECORD = {
    "id": "u-1",
    "userName": "Ada@Example.COM",
    "externalId": "EXT-9",
    "active": True,
    "name": {"givenName": "Ada", "familyName": "Lovelace"},
    "emails": [{"value": "ada@example.com", "type": "work"}],
    "groups": [{"value": "g-1", "display": "Engineering"}],
}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ('"userName" eq "ada@example.com"', True),  # case-insensitive
        ('"userName" eq "mallory@example.com"', False),
        ('userName eq "ADA@example.com"', True),  # unquoted attribute tolerated
        ('"id" eq "u-1"', True),
        ('"externalId" eq "ext-9"', True),
        ('"name.familyName" sw "Love"', True),
        ('"emails.value" co "example"', True),
        ('"groups.display" eq "Engineering"', True),
        ('"active" eq "true"', True),
        ('"active" ne "false"', True),
        ('"memberOf" eq "ali"', True),  # unknown attribute => ignored
        ('"userName" eq "ada@example.com" and "id" eq "u-1"', True),
        ('"userName" eq "ada@example.com" and "id" eq "other"', False),
        ('"userName" eq "x" or "id" eq "u-1"', True),
        ('not ("id" eq "other")', True),
        ('("id" eq "u-1" or "id" eq "zz") and not "active" eq "false"', True),
        (None, True),  # no filter => everything
    ],
)
def test_filter_matching(expression, expected):
    assert matches_filter(parse_filter(expression), USER_RECORD, "User") is expected


def test_multivalued_ne_semantics():
    record = {"id": "u-2", "emails": []}
    assert matches_filter(parse_filter('"emails.value" ne "x"'), record, "User") is True
    assert matches_filter(parse_filter('"emails.value" eq "x"'), record, "User") is False


@pytest.mark.parametrize(
    "expression",
    [
        '"userName" pr "x"',  # presence test: unsupported comparator
        '"userName" eq ',  # dangling operand
        '("id" eq "u-1"',  # unclosed parenthesis
        '"userName"',  # no comparison at all
        '"" eq "x"',  # empty attribute
        '"userName" dt "2026-01-01"',  # date comparator: unsupported
    ],
)
def test_malformed_or_unsupported_filters_are_refused(expression):
    with pytest.raises(ScimApiError) as caught:
        parse_filter(expression)
    assert caught.value.scim_type == "invalidFilter"
    assert caught.value.status_code == 400


def test_escaped_quotes_inside_a_value_survive():
    node = parse_filter(r'"name.givenName" eq "Ada \"Q\""')
    assert node == ("cmp", "name.givenName", "eq", 'Ada "Q"')


def test_numeric_comparisons_work():
    record = {"id": "7", "externalId": "12"}
    assert matches_filter(parse_filter('"id" gt "3"'), record, "User") is True
    assert matches_filter(parse_filter('"id" lt "3"'), record, "User") is False


def test_group_attribute_table_is_distinct_from_users():
    group = {"id": "g-1", "displayName": "Engineering", "members": [{"value": "a@b.c"}]}
    assert matches_filter(parse_filter('"displayName" eq "engineering"'), group, "Group")
    assert matches_filter(parse_filter('"members.value" eq "a@b.c"'), group, "Group")
    # A USER record has no displayName: the condition is ignored, not fatal.
    assert matches_filter(parse_filter('"displayName" eq "engineering"'), USER_RECORD, "User")


def test_extractor_normalises_whitespace_and_case():
    values_of = values_extractor("User")({"userName": "ada@example.com"})
    assert values_of(" UserName ") == ["ada@example.com"]
    assert values_of("nope.nope") is None


# ===========================================================================
# Payload coercion
# ===========================================================================


def test_payload_email_prefers_username_then_emails():
    assert payload_email({"userName": "  Ada@Example.COM "}) == "ada@example.com"
    assert payload_email({"emails": [{"value": "a@b.c"}]}) == "a@b.c"
    with pytest.raises(ScimApiError):
        payload_email({"name": {"givenName": "No Address"}})


def test_payload_name_splits_and_reads_shapes():
    assert payload_name({"name": {"givenName": "Ada", "familyName": "L"}}) == ("Ada", "L")
    assert payload_name({"displayName": "Ada Lovelace"}) == ("Ada", "Lovelace")
    assert payload_name({}) == (None, None)


def test_payload_groups_strips_ref_paths():
    assert payload_groups({"groups": [{"display": "/acme/Engineering"}]}) == ["Engineering"]
    assert payload_groups({"groups": ["Sales"]}) == ["Sales"]
    assert payload_groups({}) == []
    with pytest.raises(ScimApiError):
        payload_groups({"groups": "not-a-list"})


def test_payload_members_normalises_dedupes_and_blanks():
    members = payload_members(
        {"members": [{"value": " A@B.C ", "display": "A"}, {"value": "a@b.c"}, "c@d.e"]}
    )
    assert members == [
        {"value": "a@b.c", "display": "A"},
        {"value": "c@d.e", "display": "c@d.e"},
    ]


def test_payload_role_refuses_owner_and_unknown_spellings():
    assert payload_role({}, default="member") == "member"
    assert payload_role({"role": "ADMIN"}) == "admin"
    with pytest.raises(ScimApiError):
        payload_role({"role": "owner"})
    with pytest.raises(ScimApiError):
        payload_role({"role": "superuser"})


# ===========================================================================
# Credentials
# ===========================================================================


def test_generated_tokens_are_prefixed_high_entropy_and_hash_once_way():
    token = generate_scim_token()
    assert token.startswith(constants.SCIM_TOKEN_PREFIX)
    assert len(token) > 40
    digest = hash_scim_token(token)
    assert len(digest) == 64
    assert digest == hash_scim_token(token)
    assert token not in digest
    assert hash_scim_token(token) != hash_scim_token(generate_scim_token())


def test_hint_is_short_and_masked_output_never_contains_the_secret():
    token = generate_scim_token()
    hint = token_hint(token)
    assert len(hint) == len(constants.SCIM_TOKEN_PREFIX) + constants.TOKEN_HINT_CHARS
    assert mask_token(token).startswith(hint)
    assert token[len(hint) :] not in mask_token(token)


def test_principal_actor_label_namespaces_machine_actions():
    principal = ScimPrincipal(org_id="o", token_id="t", token_name="okta-production")
    assert principal.actor_label == "scim:okta-production"
    assert ScimPrincipal(org_id="o", token_id="t", token_name="").actor_label == "scim:t"


def test_token_view_never_exposes_a_digest():
    view = token_view(
        {
            "id": "t-1",
            "name": "okta",
            "token_hash": "deadbeef",
            "token_hint": "iscim_ab",
            "created_by": "admin",
            "created_at": None,
            "last_used_at": None,
            "revoked_at": None,
        }
    )
    assert "token_hash" not in view
    assert view["revoked"] is False
    assert view["token_hint"] == "iscim_ab"


class ScriptedEngine:
    """Minimal engine double: canned rows per statement kind, recorded params.

    SELECTs and writes are scripted SEPARATELY because several repository
    methods read before they write (issuance checks for a live name first).
    """

    def __init__(
        self,
        select_rows: list[dict[str, Any]] | None = None,
        write_rows: list[dict[str, Any]] | None = None,
        rowcount: int = 1,
    ) -> None:
        self.select_rows = select_rows or []
        self.write_rows = write_rows if write_rows is not None else (select_rows or [])
        self.rowcount = rowcount
        self.statements: list[tuple[str, dict[str, Any]]] = []

    def connect(self):
        return self._Ctx(collect=self.statements, engine=self)

    def begin(self):
        return self._Txn(self)

    class _Ctx:
        def __init__(self, collect, engine) -> None:
            self._collect = collect
            self._engine = engine
            self._last_sql = ""

        @property
        def _rows(self):
            sql = self._last_sql.lstrip().upper()
            if sql.startswith("SELECT"):
                return self._engine.select_rows
            return self._engine.write_rows

        @property
        def _rowcount(self):
            return self._engine.rowcount

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> bool:
            return False

        def execute(self, sql, params=None):
            self._last_sql = str(sql)
            self._collect.append((str(sql), dict(params or {})))
            return self

        def mappings(self):
            return iter(self._rows)

        @property
        def rowcount(self) -> int:
            return self._rowcount

        @property
        def returns_rows(self) -> bool:
            upper = self._last_sql.upper()
            return upper.lstrip().startswith("SELECT") or "RETURNING" in upper

    class _Txn:
        def __init__(self, engine) -> None:
            self._engine = engine

        def __enter__(self):
            return self._engine.connect().__enter__()

        def __exit__(self, *_args) -> bool:
            return False


def _scripted(
    rows: list[dict[str, Any]] | None = None,
    rowcount: int = 1,
    write_rows: list[dict[str, Any]] | None = None,
) -> tuple[ScimTokenRepository, ScriptedEngine]:
    engine = ScriptedEngine(select_rows=rows, write_rows=write_rows, rowcount=rowcount)
    return ScimTokenRepository(engine=engine), engine


def test_issue_stores_a_digest_and_returns_the_plaintext_once():
    repo, engine = _scripted(
        rows=[], write_rows=[{"id": "t-1", "org_id": "o-1", "name": "okta"}]
    )
    row, plaintext = repo.issue("o-1", "okta", created_by="admin")
    assert row["id"] == "t-1"
    _insert_statement, params = next(
        (sql, prm) for sql, prm in engine.statements if "INSERT INTO scim_tokens" in sql
    )
    assert params["token_hash"] == hash_scim_token(plaintext)
    assert plaintext not in str(params)
    assert params["token_hint"] == token_hint(plaintext)
    assert params["created_by"] == "admin"


def test_issue_refuses_an_empty_or_runaway_name():
    repo, _engine = _scripted()
    with pytest.raises(ScimApiError):
        repo.issue("o-1", "   ")
    with pytest.raises(ScimApiError):
        repo.issue("o-1", "x" * 300)


def test_issue_supersedes_only_REVOKED_names(monkeypatch):
    repo, _engine = _scripted()
    monkeypatch.setattr(
        ScimTokenRepository,
        "list_tokens",
        lambda self, org_id, *, include_revoked=False: [
            {"id": "live", "name": "okta", "revoked_at": None}
        ],
    )
    with pytest.raises(ScimApiError) as caught:
        repo.issue("o-1", "okta")
    assert caught.value.status_code == 409
    assert caught.value.scim_type == "uniqueness"


def test_authenticate_maps_a_row_to_a_principal_and_refuses_others(monkeypatch):
    repo, engine = _scripted(rows=[{"id": "t-1", "org_id": "o-1", "name": "okta"}])
    principal = repo.authenticate("whatever")
    assert (principal.org_id, principal.token_id, principal.token_name) == ("o-1", "t-1", "okta")
    sql, params = engine.statements[0]
    assert "revoked_at IS NULL" in sql
    assert params["token_hash"] == hash_scim_token("whatever")

    empty, _eng = _scripted(rows=[])
    from scim.errors import err_invalid_auth

    with pytest.raises(ScimApiError) as caught:
        empty.authenticate("bogus")
    assert caught.value.scim_type == err_invalid_auth().scim_type
    assert caught.value.status_code == 401


def test_revoke_is_org_scoped_and_reports_no_op_when_already_revoked():
    repo, engine = _scripted(rowcount=1)
    assert repo.revoke("o-1", "t-1") is True
    sql, params = engine.statements[0]
    assert "org_id = :org_id" in sql and "revoked_at IS NULL" in sql
    assert params["org_id"] == "o-1"

    gone, _eng = _scripted(rowcount=0)
    assert gone.revoke("o-1", "t-1") is False


def test_a_dead_credential_store_is_503_not_401():
    """Outage != bad token: conflating them sends operators down the wrong path."""

    class Dead(ScriptedEngine):
        def connect(self):
            raise RuntimeError("pool exhausted")

    repo = ScimTokenRepository(engine=Dead())
    with pytest.raises(ScimApiError) as caught:
        repo.authenticate("whatever")
    assert caught.value.status_code == 503
    assert caught.value.scim_type == "general"
    assert "046" in caught.value.detail


def test_touch_failures_are_swallowed():
    class Broken(ScriptedEngine):
        def begin(self):
            raise RuntimeError("pool exhausted")

    repo = ScimTokenRepository(engine=Broken())
    repo.touch("t-1")  # must not raise: telemetry never breaks authentication


# ===========================================================================
# Migration 046 - shape, chaining and the isolation stance
# ===========================================================================


def _revision_literals(path: Path) -> tuple[str | None, str | None]:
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


def _graph() -> tuple[dict[str, str], dict[str, str | None]]:
    revisions: dict[str, str] = {}
    revises: dict[str, str | None] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, down = _revision_literals(path)
        if not revision:
            continue
        revisions[revision] = path.name
        revises[revision] = down
    return revisions, revises


def test_migration_file_exists_and_chains_onto_045():
    path = MIGRATIONS_DIR / MIGRATION_FILE
    assert path.is_file(), f"{MIGRATION_FILE} must exist"
    revision, down = _revision_literals(path)
    assert revision == "046"
    assert down == "045"


def test_the_graph_has_exactly_one_head():
    revisions, revises = _graph()
    parents = {parent for parent in revises.values() if parent}
    heads = sorted(set(revisions) - parents)
    # Head bumped 050 -> 051 by kanban ST-3, 051 -> 052 by kanban T3
    # (cadence floor ten minutes), then 052 -> 053 by T8 E2E hotfix
    # (drift_events timestamp columns aligned to TIMESTAMPTZ), then
    # 053 -> 054 by T13 (notification timestamps TIMESTAMPTZ), then
    # 054 -> 055 by T15 (remaining drift/remediation-lane timestamps
    # TIMESTAMPTZ), then 055 -> 056 by T4 (notifications.proposal_id link),
    # then 056 -> 057 by t_5f0211bb (projects CM sandbox + drift columns).
    assert heads == ["060"], f"multiple heads detected: {heads}"  # bumped from 059 by card T4


def test_migration_defines_both_tables_with_org_scoping_and_role_checks():
    text = (MIGRATIONS_DIR / MIGRATION_FILE).read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS scim_tokens" in text
    assert "CREATE TABLE IF NOT EXISTS scim_groups" in text
    assert "org_id UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE" in text
    assert "CHECK (role IN ('owner', 'admin', 'member', 'viewer'))" in text
    assert "token_hash VARCHAR(64) NOT NULL UNIQUE" in text
    # One live credential per name; revoked history is preserved.
    assert "WHERE revoked_at IS NULL" in text
    assert "DROP TABLE IF EXISTS scim_groups" in text
    assert "DROP TABLE IF EXISTS scim_tokens" in text


def test_migration_documents_why_these_tables_carry_no_rls_policy():
    """The chicken-and-egg argument must stay written down (043's exclusions)."""
    text = (MIGRATIONS_DIR / MIGRATION_FILE).read_text(encoding="utf-8")
    assert "ROW LEVEL SECURITY" in text.upper()
    assert "EXCLUDED_FROM_RLS" in text or "043" in text
