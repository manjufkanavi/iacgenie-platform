# SPDX-License-Identifier: MPL-2.0
"""Migration-graph hygiene for the F2.5 drift-event table (revision 034).

Companion to ``test_remediation_migration_chain.py`` and
``test_state_versions_migration_chain.py``: alembic walks LINKS, not integers, so
a duplicate revision id or a forked chain stays invisible until
``alembic upgrade head`` detonates on somebody's laptop. On 2026-12-10 THREE
files claimed revision ``020``, and this very card nearly re-used ``032`` - a
numeral another workstream's ``032_import_sessions`` already held. Everything
here is parsed with :mod:`ast` and plain text: no database, no alembic runtime,
no network, which is exactly why it can run in the ordinary unit suite.

Guards encoded:

  * ``034`` exists, declares ``revision = "034"`` matching its filename prefix,
    and chains onto the revision that was the TIP of the tree when it was
    authored (links, not numerals - see the module docstring of the migration);
  * the WHOLE graph still has ONE head and no cycles, and walking DOWN from 033
    traverses the spine it sits on. The head is deliberately NOT pinned: parallel
    workstreams legitimately stack above this revision;
  * revision ``018`` stays UNREFERENCED - it is a reserved gap (deferred to
    F2.4), and filling it would rewrite history for every existing checkout;
  * the table, its three indexes and every column the router selects are present,
    the downgrade drops them, and NO foreign key sneaks in (soft refs are the
    documented house style, cf. migrations 021/023);
  * ``routers/drift._EVENT_COLUMNS`` and the DDL agree column for column;
  * the P5.5 chat revision ``047`` exists, chains onto ``046``, widens
    ``drift_alert_settings`` with the four Slack/Teams columns idempotently, undoes
    exactly those on downgrade, and leaves dispatcher and settings router reading
    the same column list;
  * the F2.8 alerting revision ``039`` exists, chains onto ``038``, creates the
    three alerting tables with replay-safe DDL, and keeps its references soft.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_migration_chain.py -q
"""

import ast
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
ROUTER_PATH = BACKEND_ROOT / "routers" / "drift.py"
APP_FACTORY_PATH = BACKEND_ROOT / "app_factory.py"

#: The revision this card introduces, and the spine beneath it.
DRIFT_REVISION = "034"
MIGRATION_FILE = f"{DRIFT_REVISION}_drift_events.py"

#: The F2.7 Layer-B revision stacked ABOVE it: ``advisory_only``, the source
#: index and ``cm_fact_snapshots``. Guards live here too rather than in a second
#: chain file, because the graph is ONE graph and two files arguing about it is
#: how a contradiction survives review. Planned as ``037``; ``037_repo_adoption``
#: (F6.5) committed above it mid-authoring, so the numeral moved (links, not
#: numerals - see that migration's NUMBERING NOTE).
CM_REVISION = "038"
CM_PARENT = "037"
CM_MIGRATION_FILE = f"{CM_REVISION}_cm_drift_layer_b.py"

#: The F2.8 alerting revision stacked above it: the notification inbox, the
#: per-workspace channel policy and the delivery ledger. Guards live here too
#: rather than in a third chain file - the graph is ONE graph.
NOTIFY_REVISION = "039"
NOTIFY_PARENT = "038"
NOTIFY_MIGRATION_FILE = f"{NOTIFY_REVISION}_drift_notifications.py"

#: The P5.5 chat-channel revision stacked above the alerting lane: four columns
#: on ``drift_alert_settings`` (Slack + Teams intent and endpoint). Guards live
#: here for the same reason as the others - the graph is ONE graph.
CHAT_REVISION = "047"
CHAT_PARENT = "046"
CHAT_MIGRATION_FILE = f"{CHAT_REVISION}_slack_teams_alert_channels.py"

#: The P4.1 correlation revision stacked above the drift spine: the two nullable
#: ``drift_events`` correlation keys (``component_id`` VARCHAR + ``target_refs``
#: JSONB) and their partial index. Guards live here for the same reason as the
#: others - the graph is ONE graph.
CORRELATION_REVISION = "059"
CORRELATION_PARENT = "058"
CORRELATION_MIGRATION_FILE = f"{CORRELATION_REVISION}_drift_event_correlation.py"

#: The four columns P5.5 owes ``drift_alert_settings``, and the spelling both the
#: dispatcher and the settings router must use to read them.
CHAT_COLUMNS = (
    "slack_enabled BOOLEAN NOT NULL DEFAULT FALSE",
    "slack_webhook_url TEXT",
    "teams_enabled BOOLEAN NOT NULL DEFAULT FALSE",
    "teams_webhook_url TEXT",
)

#: ``ALTER TABLE ... ADD COLUMN`` statements widen a table OUTSIDE its original
#: CREATE, so the router-vs-DDL agreement check has to fold them in or it would
#: fail on every legitimately added column. Migration files split SQL across
#: implicit Python string literals, so the raw source is stitched back together
#: (continuations joined, quotes dropped) before matching.
_ALTER_ADD_COLUMN_RE = re.compile(
    r"ALTER\s+TABLE\s+drift_events\s+ADD\s+COLUMN\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?(?P<column>\w+)\s+"
    r"(?P<type>VARCHAR|CHAR|TEXT|TIMESTAMPTZ|TIMESTAMP|DATE|INTEGER|BIGINT|BOOLEAN|JSON|JSONB)\b",
    re.IGNORECASE,
)


def _sql_surface(text: str) -> str:
    """A migration's SQL as ONE comparable string (literals stitched, quotes gone).

    Statements are written across implicit Python string-literal continuations
    (``"ALTER TABLE drift_events " "ADD COLUMN ..."``); collapsing whitespace
    alone leaves the quotation marks in the middle of every statement, which
    makes any substring assertion about the SQL false.
    """
    stitched = re.sub(r'"\s*\n\s*"', " ", text)
    # Double quotes are PYTHON syntax and go; SINGLE quotes are SQL string
    # literals and stay, so ``'{}'::jsonb`` remains the value it declares.
    stitched = stitched.replace('"', " ")
    return " ".join(stitched.split()).rstrip(";").replace("; ", " ")

#: Reserved-for-drift-history gap. Never referenced, never reused.
RESERVED_GAP = "018"

#: Columns the normalized table owes the router, the worker and the auditor.
REQUIRED_COLUMNS = (
    "id VARCHAR NOT NULL",
    "workspace_id VARCHAR NOT NULL",
    "project_id VARCHAR",
    "source VARCHAR NOT NULL DEFAULT 'tofu'",
    "scan_id VARCHAR",
    "resource_address VARCHAR",
    "action VARCHAR",
    "attribute_diff TEXT",
    "severity VARCHAR NOT NULL DEFAULT 'medium'",
    "status VARCHAR NOT NULL DEFAULT 'open'",
    "detected_at TIMESTAMP",
    "created_at TIMESTAMP NOT NULL",
    "updated_at TIMESTAMP NOT NULL",
    "acknowledged_by VARCHAR",
    "acknowledged_at TIMESTAMP",
    "snoozed_until TIMESTAMP",
    "resolved_by VARCHAR",
    "resolved_at TIMESTAMP",
    "resolution_note TEXT",
)

INDEXES = (
    ("idx_drift_events_ws", "ON drift_events (workspace_id, detected_at)"),
    ("idx_drift_events_proj_status", "ON drift_events (project_id, status)"),
    ("idx_drift_events_scan", "ON drift_events (scan_id)"),
)


# ---------------------------------------------------------------------------
# Graph introspection (stdlib only)
# ---------------------------------------------------------------------------


def _revision_literals(path: Path) -> Tuple[Optional[str], Optional[str]]:
    """Pull the scalar ``revision`` / ``down_revision`` literals out of a file."""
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


def _graph() -> Tuple[Dict[str, str], Dict[str, Optional[str]]]:
    """Map ``revision -> filename`` and ``revision -> down_revision``."""
    revisions: Dict[str, str] = {}
    revises: Dict[str, Optional[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, down_revision = _revision_literals(path)
        if not revision:
            continue  # legacy file without a scalar literal: nothing to chain
        revisions[revision] = path.name
        revises[revision] = down_revision
    return revisions, revises


def _heads(revises: Dict[str, Optional[str]]) -> List[str]:
    return sorted({revision for revision in _graph()[0] if revision not in set(revises.values())})


def _walk_down(revision: str, revises: Dict[str, Optional[str]]) -> List[str]:
    """Follow ``down_revision`` links upwards-through-history from ``revision``."""
    walked: List[str] = []
    cursor: Optional[str] = revision
    while cursor:
        walked.append(cursor)
        cursor = revises.get(cursor)
    return walked


def _migration_text() -> str:
    path = MIGRATIONS_DIR / MIGRATION_FILE
    assert path.is_file(), f"migration {MIGRATION_FILE} must exist"
    return path.read_text(encoding="utf-8")


def _cm_migration_text() -> str:
    path = MIGRATIONS_DIR / CM_MIGRATION_FILE
    assert path.is_file(), f"migration {CM_MIGRATION_FILE} must exist"
    return path.read_text(encoding="utf-8")


def _notify_migration_text() -> str:
    path = MIGRATIONS_DIR / NOTIFY_MIGRATION_FILE
    assert path.is_file(), f"migration {NOTIFY_MIGRATION_FILE} must exist"
    return path.read_text(encoding="utf-8")


def _chat_migration_text() -> str:
    path = MIGRATIONS_DIR / CHAT_MIGRATION_FILE
    assert path.is_file(), f"migration {CHAT_MIGRATION_FILE} must exist"
    return path.read_text(encoding="utf-8")


def _correlation_migration_text() -> str:
    path = MIGRATIONS_DIR / CORRELATION_MIGRATION_FILE
    assert path.is_file(), f"migration {CORRELATION_MIGRATION_FILE} must exist"
    return path.read_text(encoding="utf-8")


def _correlation_executed_sql() -> List[str]:
    """Only the SQL 059 actually EXECUTES (``op.execute`` calls, via AST).

    The WHY-docstring prose mentions ``NOT NULL``/``REFERENCES`` while arguing
    AGAINST them, so statement-shape assertions must read executed SQL, not the
    raw file. Implicit string-literal concatenation inside each call is joined.
    """
    tree = ast.parse(_correlation_migration_text())
    executed: List[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "execute"):
            continue
        if not (isinstance(func.value, ast.Name) and func.value.id == "op"):
            continue
        parts = []
        for part in node.args:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                parts.append(part.value)
            else:  # non-literal arg (never expected here): keep it visible
                parts.append(ast.unparse(part))
        executed.append(" ".join(parts))
    return [" ".join(sql.split()) for sql in executed]


def _setting_column_tuple(module_path: Path, name: str) -> Tuple[str, ...]:
    """Read a ``_SETTING_COLUMNS``-style tuple out of a module WITHOUT importing it."""
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    for node in tree.body:
        target = node.targets[0] if isinstance(node, ast.Assign) else getattr(node, "target", None)
        if not isinstance(target, ast.Name) or target.id != name:
            continue
        if isinstance(node.value, (ast.Tuple, ast.List)):
            return tuple(str(element.value) for element in node.value.elts)
    raise AssertionError(f"{module_path.name} must declare a tuple named {name}")


def _effective_ddl_columns() -> set:
    """Columns ``drift_events`` REALLY has: the CREATE plus every ALTER since.

    Migration 037 adds ``advisory_only`` with ``ALTER TABLE ... ADD COLUMN``, so
    a check that only read 034's CREATE would report the router as lying about a
    column the database does have.
    """
    columns = set(
        re.findall(
            r"^\s+(\w+)\s+(?:VARCHAR|CHAR|TEXT|TIMESTAMP|DATE|INTEGER|BIGINT|BOOLEAN|JSON|JSONB)\b",
            _migration_text(),
            re.MULTILINE,
        )
    )
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        raw = path.read_text(encoding="utf-8")
        for match in _ALTER_ADD_COLUMN_RE.finditer(_sql_surface(raw)):
            columns.add(match.group("column"))
    return columns


def _router_columns() -> Tuple[str, ...]:
    """Read ``_EVENT_COLUMNS`` out of the router WITHOUT importing FastAPI."""
    tree = ast.parse(ROUTER_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target  # annotated declaration: _EVENT_COLUMNS: Tuple[...] = (...)
        else:
            continue
        if not isinstance(target, ast.Name) or target.id != "_EVENT_COLUMNS":
            continue
        if isinstance(node.value, (ast.Tuple, ast.List)):
            return tuple(str(el.value) for el in node.value.elts)
    raise AssertionError("routers/drift.py must declare a tuple named _EVENT_COLUMNS")


# ---------------------------------------------------------------------------
# Graph hygiene
# ---------------------------------------------------------------------------


def test_no_two_migrations_claim_the_same_revision():
    """The near-miss this card avoided: 032 was already spoken for."""
    revisions: Dict[str, str] = {}
    collisions: List[str] = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        if not revision:
            continue
        if revision in revisions:
            collisions.append(f"{revisions[revision]} and {path.name} both declare {revision!r}")
        revisions[revision] = path.name
    assert not collisions, "duplicate alembic revision ids: " + "; ".join(collisions)


def test_there_is_exactly_one_head():
    """One head, or ``upgrade head`` is a coin toss between branches."""
    _, revises = _graph()
    heads = _heads(revises)
    assert len(heads) == 1, f"expected exactly one migration head, got {heads}"


def test_filename_prefix_matches_its_revision_id():
    """Convention from WORKSPACE-CONVENTIONS.md: ``033_x.py`` declares ``033``."""
    mismatches = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        prefix = path.name.split("_", 1)[0]
        if revision and revision.isdigit() and revision != prefix:
            mismatches.append(f"{path.name} declares revision {revision!r}")
    assert not mismatches, "; ".join(mismatches)


def test_drift_revision_chains_onto_the_tip_it_was_written_against():
    """033 revises whatever was the head of the tree at authoring time.

    The plan sketched ``032``; by the time it was written ``032_import_sessions``
    and ``033_import_artifacts`` already existed, so the numeral moved instead of
    forking the graph beside somebody else's head. What
    matters is that the link RESOLVES - alembic walks ids, never filenames.
    """
    path = MIGRATIONS_DIR / MIGRATION_FILE
    assert path.is_file(), f"migration {MIGRATION_FILE} must exist"
    revision, down_revision = _revision_literals(path)

    assert revision == DRIFT_REVISION
    assert down_revision, "the drift-events revision must chain onto a parent"
    assert down_revision != DRIFT_REVISION, "a revision cannot revise itself"

    revisions, revises = _graph()
    assert down_revision in revisions, (
        f"{DRIFT_REVISION} chains onto {down_revision}, which no migration declares"
    )
    assert revises[DRIFT_REVISION] == down_revision


def test_walk_from_the_drift_revision_is_linear_and_reaches_the_spine():
    """No cycles, and the F2.x spine beneath it is still contiguous."""
    revisions, revises = _graph()
    walked = _walk_down(DRIFT_REVISION, revises)

    assert walked[0] == DRIFT_REVISION
    assert len(set(walked)) == len(walked), f"cycle in the migration chain: {walked}"
    # Every link that points at a revision must find one, until the base.
    for position, revision in enumerate(walked[:-1]):
        parent = revises.get(revision)
        assert parent in revisions, f"{revision} chains onto unknown {parent}"
        assert walked[position + 1] == parent
    # 031 (rollback artifacts) is the last COMMITTED head beneath this wave; it
    # is reachable whenever every numeric revision stacked above it is present.
    # Legacy files declare slug ids (``001_create_oauth_tables``), so only digit
    # ids participate in the arithmetic.
    spines_above = [
        revision
        for revision in walked[1:]
        if revision.isdigit() and int(revision) > 31 and revision in revisions
    ]
    if "031" in revisions and len(spines_above) == sum(
        1 for revision in walked[1:] if revision.isdigit() and int(revision) > 31
    ):
        assert "031" in walked, f"031 is unreachable from {DRIFT_REVISION}: {walked}"


def test_reserved_gap_018_is_still_referenced_by_nobody():
    """018 was reserved for drift history and DEFERRED; filling it rewrites history."""
    _, revises = _graph()
    assert RESERVED_GAP not in revises.values(), (
        f"revision {RESERVED_GAP} is a reserved gap and must stay unreferenced"
    )


# ---------------------------------------------------------------------------
# Table shape
# ---------------------------------------------------------------------------


def test_migration_creates_and_drops_the_drift_events_table():
    text = _migration_text()

    assert "CREATE TABLE IF NOT EXISTS drift_events" in text
    assert "DROP TABLE IF EXISTS drift_events" in text


def test_migration_pins_every_required_column():
    """The columns the router, the worker and the auditor all depend upon.

    Compared against whitespace-COLLAPSED text: this migration aligns its column
    declarations for readability (``id               VARCHAR NOT NULL``), and a
    spelling test that cared about padding would be testing tabs, not schema.
    """
    text = " ".join(_migration_text().split())

    for column in REQUIRED_COLUMNS:
        assert " ".join(column.split()) in text, (
            f"migration {DRIFT_REVISION} is missing column {column!r}"
        )


def test_lookup_indexes_exist():
    """The three reads the API performs each earn an index."""
    text = _migration_text()

    for name, clause in INDEXES:
        assert name in text, f"missing index {name}"
        assert clause in text, f"index {name} is not built {clause}"


def test_references_stay_soft():
    """House style (021/023): joins are analytical, never policed by the DB."""
    upper = _migration_text().upper()

    assert "FOREIGN KEY (" not in upper, "drift_events must not declare a foreign key"
    assert "REFERENCES" not in upper, "no foreign-key REFERENCES may appear here"


def test_router_and_ddl_agree_on_the_column_set():
    """A rename in EITHER file must fail here rather than at 3am in production."""
    # Column declarations live inside the op.execute() SQL literal, indented for
    # readability; match "name TYPE" rather than betting on the indentation
    # width. Later ALTERs (037's ``advisory_only``) are folded in first.
    ddl_columns = _effective_ddl_columns()
    router_columns = set(_router_columns())

    assert router_columns, "the router declares no event columns"
    assert router_columns <= ddl_columns, (
        f"router selects columns the table does not have: {sorted(router_columns - ddl_columns)}"
    )
    assert len(_router_columns()) == len(set(_router_columns())), "duplicate column in router"


def test_service_vocabulary_matches_the_router_and_the_migration():
    """One vocabulary, three spellings - they must not drift apart."""
    from services.drift import events

    text = _migration_text()

    #: Statuses introduced AFTER revision 034 ('accepted' pre-dates kanban
    #: 4.2; 'waived'/'dismissed' arrived with migration 058). The column
    #: carries no CHECK constraint (034 declares plain VARCHAR DEFAULT
    #: 'open'), so vocabulary added at the API edge legitimately never
    #: appears in 034's text.
    post_034 = {"accepted", "waived", "dismissed"}

    for status in events.EVENT_STATUSES:
        if status in post_034:
            continue
        assert f"'{status}'" in text or status in text
    for severity in events.SEVERITY_LEVELS:
        assert f"'{severity}'" in text or severity in text
    assert events.SOURCE_TOFU in text
    assert '"open"' in ROUTER_PATH.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# F2.7 Layer B (revision 037) - companion guards
# ---------------------------------------------------------------------------


def test_cm_drift_revision_exists_and_chains_onto_its_parent():
    """037 revises 036 - links, not numerals, but the link must RESOLVE."""
    revision, down_revision = _revision_literals(MIGRATIONS_DIR / CM_MIGRATION_FILE)

    assert revision == CM_REVISION
    assert down_revision == CM_PARENT
    revisions, revises = _graph()
    assert CM_REVISION in revisions, f"{CM_MIGRATION_FILE} must be discoverable by alembic"
    assert revises[CM_REVISION] == CM_PARENT
    assert CM_PARENT in revisions, f"{CM_REVISION} chains onto {CM_PARENT}, which does not exist"


def test_cm_drift_revision_still_leaves_exactly_one_head():
    """Stacking above 036 must not fork the graph beside somebody else's head."""
    _, revises = _graph()
    heads = _heads(revises)

    assert len(heads) == 1, f"expected exactly one migration head, got {heads}"
    walked = _walk_down(CM_REVISION, revises)
    assert walked[0] == CM_REVISION
    assert len(set(walked)) == len(walked), f"cycle in the migration chain: {walked}"
    assert DRIFT_REVISION in walked, "the F2.5 spine must still sit beneath Layer B"


def test_cm_drift_migration_adds_the_advisory_column_and_index():
    text = _sql_surface(_cm_migration_text())

    assert (
        "ALTER TABLE drift_events ADD COLUMN IF NOT EXISTS advisory_only "
        "BOOLEAN NOT NULL DEFAULT FALSE" in text
    ), "drift_events.advisory_only must exist, NOT NULL, defaulting to EVIDENCE"
    assert "CREATE INDEX IF NOT EXISTS idx_drift_events_source ON drift_events (source, detected_at)" in text


def test_cm_drift_migration_creates_the_fact_snapshot_table():
    text = _sql_surface(_cm_migration_text())

    assert "CREATE TABLE IF NOT EXISTS cm_fact_snapshots" in text
    for column in (
        "id VARCHAR(64) PRIMARY KEY,",
        "project_id VARCHAR(64) NOT NULL,",
        "binding_id VARCHAR(64) NOT NULL,",
        "cm_type VARCHAR(16) NOT NULL,",
        "facts JSONB NOT NULL DEFAULT '{}'::jsonb,",
        "captured_at TIMESTAMP NOT NULL,",
        "created_at TIMESTAMP NOT NULL DEFAULT now()",
    ):
        assert " ".join(column.split()) in text, f"cm_fact_snapshots is missing {column!r}"
    assert (
        "CREATE INDEX IF NOT EXISTS ix_cm_fact_snapshots_binding "
        "ON cm_fact_snapshots (binding_id, captured_at)" in text
    )


def test_cm_drift_downgrade_is_complete_and_reverse_ordered():
    """A rollback that leaves debris breaks the next upgrade for everybody."""
    text = _sql_surface(_cm_migration_text())

    assert "DROP INDEX IF EXISTS ix_cm_fact_snapshots_binding" in text
    assert "DROP TABLE IF EXISTS cm_fact_snapshots" in text
    assert "DROP INDEX IF EXISTS idx_drift_events_source" in text
    assert "ALTER TABLE drift_events DROP COLUMN IF EXISTS advisory_only" in text
    # Reverse order: the index goes before the table it belongs to, and the
    # column goes last (dropping it first would break the index drop above).
    assert text.index("ix_cm_fact_snapshots_binding") < text.index("DROP TABLE IF EXISTS cm_fact_snapshots")
    assert text.index("DROP TABLE IF EXISTS cm_fact_snapshots") < text.index(
        "DROP COLUMN IF EXISTS advisory_only"
    )


def test_cm_drift_references_stay_soft():
    """House style (017/021/023/034): joins are analytical, never policed."""
    upper = _cm_migration_text().upper()

    assert "FOREIGN KEY (" not in upper
    assert "REFERENCES" not in upper


def test_router_exposes_the_advisory_flag_and_the_cm_trigger():
    """The API surface F2.7 added must actually be wired to the new column."""
    router_text = ROUTER_PATH.read_text(encoding="utf-8")

    assert "advisory_only" in _router_columns(), "the router must select advisory_only"
    assert '"advisory_only"' in router_text
    assert "@router.post(\"/scans/cm\"" in router_text
    assert "CM_DRIFT_ENQUEUE_FAILED" in router_text


def test_cm_service_vocabulary_matches_the_migration():
    """Producers, layer label and pseudo-address prefixes stay in one voice."""
    from services.drift import cm_events

    text = _cm_migration_text()

    for source in (
        cm_events.SOURCE_CHEF,
        cm_events.SOURCE_PUPPET,
        cm_events.SOURCE_ANSIBLE,
    ):
        assert source in text or source.upper() in text.upper()
    assert cm_events.SCAN_LAYER_B == "b"
    assert "cm_fact_snapshots" in text


# -------------------------------------------------------------------------
# F2.8 alerting (revision 039) - companion guards
# ---------------------------------------------------------------------------


def test_drift_notifications_revision_exists_and_chains_onto_its_parent():
    """039 revises 038 - the link must RESOLVE, and the graph stay linear."""
    revision, down_revision = _revision_literals(MIGRATIONS_DIR / NOTIFY_MIGRATION_FILE)

    assert revision == NOTIFY_REVISION
    assert down_revision == NOTIFY_PARENT
    revisions, revises = _graph()
    assert NOTIFY_REVISION in revisions, f"{NOTIFY_MIGRATION_FILE} must be discoverable by alembic"
    assert revises[NOTIFY_REVISION] == NOTIFY_PARENT
    assert NOTIFY_PARENT in revisions, f"{NOTIFY_REVISION} chains onto {NOTIFY_PARENT}, which does not exist"


def test_drift_notifications_revision_leaves_exactly_one_head():
    """Stacking above 038 must not fork the graph beside somebody else's head."""
    _, revises = _graph()
    heads = _heads(revises)

    assert len(heads) == 1, f"expected exactly one migration head, got {heads}"
    walked = _walk_down(NOTIFY_REVISION, revises)
    assert walked[0] == NOTIFY_REVISION
    assert len(set(walked)) == len(walked), f"cycle in the migration chain: {walked}"
    for ancestor in (DRIFT_REVISION, CM_REVISION):
        assert ancestor in walked, "the F2.5/F2.7 spine must still sit beneath the alerting lane"


def test_drift_notifications_migration_creates_the_three_tables():
    text = _sql_surface(_notify_migration_text())

    assert "CREATE TABLE IF NOT EXISTS notifications" in text
    assert "CREATE TABLE IF NOT EXISTS drift_alert_settings" in text
    assert "CREATE TABLE IF NOT EXISTS drift_alert_deliveries" in text
    for column in (
        "user_id VARCHAR NOT NULL,",
        "kind VARCHAR NOT NULL DEFAULT 'drift_alert',",
        "read_at TIMESTAMP,",
        "workspace_id VARCHAR NOT NULL,",
        "project_id VARCHAR NOT NULL DEFAULT '',",
        "min_severity VARCHAR NOT NULL DEFAULT 'high',",
        "cooldown_minutes INTEGER NOT NULL DEFAULT 60,",
        "channel VARCHAR NOT NULL,",
        "status VARCHAR NOT NULL,",
    ):
        assert " ".join(column.split()) in text, f"the alerting DDL is missing {column!r}"


def test_drift_notifications_indexes_exist_and_the_downgrade_is_reverse_ordered():
    text = _sql_surface(_notify_migration_text())

    for index in (
        "ix_notifications_user_created",
        "ix_notifications_user_unread",
        "ix_notifications_workspace",
        "ix_drift_alert_settings_scope",
        "ix_drift_alert_deliveries_ws_created",
    ):
        assert f"CREATE INDEX IF NOT EXISTS {index}" in text, f"{index} must exist"
        assert f"DROP INDEX IF EXISTS {index}" in text, f"{index} must be droppable"

    # Reverse order: the receipts go first, the POLICY last (losing a configured
    # channel cannot be undone by re-running a scan).
    assert text.index("DROP TABLE IF EXISTS drift_alert_deliveries") < text.index(
        "DROP TABLE IF EXISTS drift_alert_settings"
    )
    assert text.index("DROP TABLE IF EXISTS drift_alert_settings") < text.index(
        "DROP TABLE IF EXISTS notifications"
    )


def test_drift_notifications_references_stay_soft():
    """House style (017/021/023/034/038): joins are analytical, never policed."""
    upper = _notify_migration_text().upper()

    assert "FOREIGN KEY (" not in upper
    assert "REFERENCES" not in upper


def test_notifier_vocabulary_matches_the_alerting_migration():
    """Dispatcher, router and DDL must speak one vocabulary."""
    from routers import notifications as notifications_router
    from services.drift import notifier

    text = _notify_migration_text()

    for channel in (
        notifier.CHANNEL_BELL,
        notifier.CHANNEL_EMAIL,
        notifier.CHANNEL_WEBHOOK,
    ):
        assert f"'{channel}'" in text, f"channel {channel!r} is undocumented in the DDL"
    for status in (
        notifier.DELIVERY_SENT,
        notifier.DELIVERY_SKIPPED,
        notifier.DELIVERY_FAILED,
    ):
        assert f"'{status}'" in text, f"delivery status {status!r} is undocumented in the DDL"
    for severity, rank in notifier.SEVERITY_RANK.items():
        assert severity in ("low", "medium", "high", "critical")
        assert rank >= 0
    assert notifications_router.ADMIN_ROLES == tuple(notifier.NOTIFY_ROLES)
    assert "notifications_router" in APP_FACTORY_PATH.read_text(encoding="utf-8"), (
        "the notifications router must be mounted beside the drift/remediation routers"
    )

    """Producers, layer label and pseudo-address prefixes stay in one voice."""
    from services.drift import cm_events

    text = _cm_migration_text()

    for source in (
        cm_events.SOURCE_CHEF,
        cm_events.SOURCE_PUPPET,
        cm_events.SOURCE_ANSIBLE,
    ):
        assert source in text or source.upper() in text.upper()
    assert cm_events.SCAN_LAYER_B == "b"
    assert "cm_fact_snapshots" in text


# ---------------------------------------------------------------------------
# P5.5 - Slack + Teams chat channels (revision 047)
# ---------------------------------------------------------------------------


def test_slack_teams_revision_exists_and_chains_onto_its_parent():
    """047 revises 046 - the link must RESOLVE, and the graph stay linear."""
    revision, down_revision = _revision_literals(MIGRATIONS_DIR / CHAT_MIGRATION_FILE)

    assert revision == CHAT_REVISION
    assert down_revision == CHAT_PARENT
    revisions, revises = _graph()
    assert CHAT_REVISION in revisions, f"{CHAT_MIGRATION_FILE} must be discoverable by alembic"
    assert revises[CHAT_REVISION] == CHAT_PARENT
    assert CHAT_PARENT in revisions, f"{CHAT_REVISION} chains onto {CHAT_PARENT}, which does not exist"


def test_slack_teams_revision_leaves_exactly_one_head():
    """Stacking above 046 must not fork the graph beside somebody else's head."""
    _, revises = _graph()
    heads = _heads(revises)

    assert len(heads) == 1, f"expected exactly one migration head, got {heads}"
    walked = _walk_down(CHAT_REVISION, revises)
    assert walked[0] == CHAT_REVISION
    assert len(set(walked)) == len(walked), f"cycle in the migration chain: {walked}"
    for ancestor in (DRIFT_REVISION, CM_REVISION, NOTIFY_REVISION):
        assert ancestor in walked, "the drift/alerting spine must sit beneath the chat channels"


def test_slack_teams_migration_adds_the_four_columns_idempotently():
    """Intent AND endpoint per provider, added replay-safely onto 039's table."""
    text = _sql_surface(_chat_migration_text())

    for column in CHAT_COLUMNS:
        assert (
            f"ALTER TABLE drift_alert_settings ADD COLUMN IF NOT EXISTS {column}" in text
        ), f"drift_alert_settings.{column} must be added idempotently"


def test_slack_teams_downgrade_removes_exactly_what_it_added():
    text = _sql_surface(_chat_migration_text())

    for column in CHAT_COLUMNS:
        name = column.split()[0]
        assert (
            f"ALTER TABLE drift_alert_settings DROP COLUMN IF EXISTS {name}" in text
        ), f"downgrade must undo {name}"
    assert "CREATE TABLE" not in text, "this revision widens a table; it creates nothing"


def test_notifier_and_router_read_the_same_chat_columns():
    """Dispatcher and settings router must agree column for column (P5.5)."""
    notifier_columns = _setting_column_tuple(BACKEND_ROOT / "services/drift/notifier.py", "_SETTING_COLUMNS")
    router_columns = _setting_column_tuple(BACKEND_ROOT / "routers/notifications.py", "_SETTING_COLUMNS")

    for column in ("slack_enabled", "slack_webhook_url", "teams_enabled", "teams_webhook_url"):
        assert column in notifier_columns, f"dispatcher cannot read {column}"
        assert column in router_columns, f"settings API cannot read {column}"
    # The router's tuple additionally carries the audit timestamps; everything
    # before them must match the dispatcher's list exactly (positional drivers).
    assert router_columns[: len(router_columns) - 2] == notifier_columns


# ---------------------------------------------------------------------------
# P4.1 companion guards: 059 drift-event correlation (component_id/target_refs)
# ---------------------------------------------------------------------------


def test_correlation_revision_exists_and_chains_onto_its_parent():
    """059 revises 058 - the link must RESOLVE, and the graph stay linear."""
    revision, down_revision = _revision_literals(MIGRATIONS_DIR / CORRELATION_MIGRATION_FILE)

    assert revision == CORRELATION_REVISION
    assert down_revision == CORRELATION_PARENT
    revisions, revises = _graph()
    assert CORRELATION_REVISION in revisions, (
        f"{CORRELATION_MIGRATION_FILE} must be discoverable by alembic"
    )
    assert revises[CORRELATION_REVISION] == CORRELATION_PARENT
    assert CORRELATION_PARENT in revisions, (
        f"{CORRELATION_REVISION} chains onto {CORRELATION_PARENT}, which does not exist"
    )


def test_correlation_revision_leaves_exactly_one_head():
    """Stacking above 058 must not fork the graph beside somebody else's head."""
    _, revises = _graph()
    heads = _heads(revises)

    assert len(heads) == 1, f"expected exactly one migration head, got {heads}"
    walked = _walk_down(CORRELATION_REVISION, revises)
    assert walked[0] == CORRELATION_REVISION
    assert len(set(walked)) == len(walked), f"cycle in the migration chain: {walked}"
    # F2.5 events, F2.7 Layer B and the F2.8 alerting spine must all still sit
    # beneath the correlation keys.
    for ancestor in (DRIFT_REVISION, CM_REVISION, NOTIFY_REVISION):
        assert ancestor in walked, "the drift spine must sit beneath the correlation keys"


def test_correlation_migration_adds_the_two_nullable_columns():
    """Both columns added replay-safely, and NEITHER carries NOT NULL or DEFAULT
    (constraint 1: additive + nullable only; old rows read NULL, nothing rewritten)."""
    executed = _correlation_executed_sql()

    for column, kind in (("component_id", "VARCHAR"), ("target_refs", "JSONB")):
        statements = [
            sql for sql in executed
            if sql.startswith(f"ALTER TABLE drift_events ADD COLUMN IF NOT EXISTS {column} ")
        ]
        assert len(statements) == 1, (
            f"drift_events.{column} {kind} must be added exactly once, idempotently"
        )
        # Pin constraint 1 on the statement ITSELF, not just its absence.
        assert statements[0].upper().endswith(f"{column} {kind};") or \
            f" {kind};" in statements[0], (
            f"{column} must carry no NOT NULL and no DEFAULT after its type"
        )
        assert "NOT NULL" not in statements[0].upper(), f"{column} must stay nullable"
        assert "DEFAULT" not in statements[0].upper(), f"{column} must carry no default"


def test_correlation_index_exists_and_downgrade_is_reverse_ordered():
    """The partial btree exists with its WHERE clause; downgrade drops INDEX first."""
    text = " ".join(_correlation_executed_sql())

    assert (
        "CREATE INDEX IF NOT EXISTS idx_drift_events_component "
        "ON drift_events (component_id) WHERE component_id IS NOT NULL" in text
    ), "the partial index (WHERE component_id IS NOT NULL) is the design, per Q4"
    assert "DROP INDEX IF EXISTS idx_drift_events_component" in text
    assert "DROP COLUMN IF EXISTS target_refs" in text
    assert "DROP COLUMN IF EXISTS component_id" in text
    index_at = text.index("DROP INDEX IF EXISTS idx_drift_events_component")
    drop_ref_at = text.index("DROP COLUMN IF EXISTS target_refs")
    drop_cid_at = text.index("DROP COLUMN IF EXISTS component_id")
    assert index_at < drop_ref_at < drop_cid_at, "downgrade must be reverse-ordered"
    for column in ("component_id", "target_refs"):
        assert f"ALTER TABLE drift_events DROP COLUMN IF EXISTS {column}" in text


def test_correlation_references_stay_soft():
    """No FOREIGN KEY / REFERENCES - house style (017/021/023/034/038): joins
    are analytical, never policed by the DB."""
    text = " ".join(_correlation_executed_sql()).upper()

    assert "FOREIGN KEY" not in text
    assert "REFERENCES" not in text
