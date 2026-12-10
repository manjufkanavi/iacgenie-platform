# SPDX-License-Identifier: MPL-2.0
"""F2.6 persistence leg - refresh upserts, manual overrides and degradation.

The parser half is pure and lives in ``test_state_addresses_parser.py``. This
file covers the HALF THAT TOUCHES A DATABASE, with a fake adapter that EMULATES
the pieces of PostgreSQL this feature relies on rather than merely recording
calls:

  * ``ON CONFLICT (workspace_id, resource_address)`` semantics, including the
    two CASE arms that keep a ``manual`` ``cm_node`` alive across refreshes;
  * positional-tuple reads (the harder driver opinion) zipped against the
    statement's own column list;
  * an optional fuse, so "the database is angry" is a testable state.

Three properties matter more than row contents:

  * A MANUAL OVERRIDE SURVIVES EVERY REFRESH - the whole reason
    ``cm_node_source`` exists;
  * ABSENCE KILLS NOTHING - a sandbox with no state contributes nothing, and a
    row missing from the newest extraction is KEPT with a stale ``last_seen``;
  * FAILURE IS REPORTED, NEVER FAKED - no adapter is ``DATABASE_UNAVAILABLE``,
    and a per-row write fault lands in ``errors`` instead of aborting the sweep.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_addresses_refresh.py -q
"""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import state_addresses as sa  # noqa: E402

#: Stand-in for a database-clock timestamp (the SQL uses CURRENT_TIMESTAMP).
SEEN = "2026-03-01T12:00:00+00:00"

#: A one-instance state, planted into temporary sandboxes by the fixtures below.
STATE_ONE_INSTANCE: Dict[str, Any] = {
    "version": 4,
    "resources": [
        {
            "mode": "managed",
            "type": "aws_instance",
            "name": "web",
            "instances": [
                {
                    "index_key": 0,
                    "schema_version": 1,
                    "attributes": {
                        "id": "i-0abc",
                        "arn": "arn:aws:ec2:eu-west-1:1:instance/i-0abc",
                        "tags": {"Name": "web-alpha"},
                    },
                }
            ],
        }
    ],
}


# ---------------------------------------------------------------------------
# Double
# ---------------------------------------------------------------------------


class FakeAddressAdapter:
    """Emulates ``state_addresses`` SQL - conflicts, guards and all.

    Raises on unrecognized SQL: a service that sprouted another query must fail
    loudly here instead of passing vacuously against a permissive double.
    """

    def __init__(self, *, fail_upsert: Optional[Exception] = None) -> None:
        self.rows: Dict[tuple, Dict[str, Any]] = {}
        self.statements: List[str] = []
        self.params: List[Dict[str, Any]] = []
        self.fail_upsert = fail_upsert

    # -- driver surface -----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        self.params.append(dict(params))

        if statement.startswith("INSERT INTO state_addresses"):
            if self.fail_upsert is not None:
                raise self.fail_upsert
            return self._upsert(statement, params)
        if statement.startswith("UPDATE state_addresses"):
            return self._update(statement, params)
        if statement.startswith("SELECT COUNT(*) AS total"):
            return [self._summary(params.get("workspace_id"))]
        if statement.startswith("SELECT "):
            return self._select(statement, params)
        raise AssertionError(f"unexpected SQL: {statement}")

    # -- emulation ----------------------------------------------------------
    @staticmethod
    def _key(workspace_id: Any, address: Any) -> tuple:
        return (str(workspace_id or ""), str(address or ""))

    def _upsert(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        key = self._key(params.get("workspace_id"), params.get("resource_address"))
        row = self.rows.get(key)
        if row is None:
            self.rows[key] = {
                "id": params.get("id"),
                "workspace_id": key[0],
                "project_id": params.get("project_id"),
                "resource_address": key[1],
                "resource_type": params.get("resource_type"),
                "cloud_id": params.get("cloud_id"),
                "arn": params.get("arn"),
                "cm_node": params.get("cm_node"),
                "cm_node_source": params.get("cm_node_source") or "derived",
                "details": params.get("details"),
                "first_seen": SEEN,
                "last_seen": SEEN,
                "created_at": SEEN,
                "updated_at": SEEN,
            }
            return []

        # ---- the ON CONFLICT arm, faithfully --------------------------------
        if params.get("project_id"):
            row["project_id"] = params["project_id"]  # COALESCE(EXCLUDED, stored)
        row["resource_type"] = params.get("resource_type")
        row["cloud_id"] = params.get("cloud_id")
        row["arn"] = params.get("arn")
        if row["cm_node_source"] != "manual":
            row["cm_node"] = params.get("cm_node")
            row["cm_node_source"] = "derived"
        row["details"] = params.get("details")
        row["last_seen"] = SEEN
        row["updated_at"] = SEEN
        return []

    def _update(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        row = self.rows.get(self._key(params.get("workspace_id"), params.get("resource_address")))
        if row is None:
            return []
        if "SET cm_node = NULL" in statement:
            row["cm_node"] = None
            row["cm_node_source"] = "derived"
        elif "cm_node_source = 'manual'" in statement:
            row["cm_node"] = params.get("cm_node")
            row["cm_node_source"] = "manual"
        else:  # pragma: no cover - an unknown UPDATE must fail loudly
            raise AssertionError(f"unrecognized UPDATE: {statement}")
        row["details"] = params.get("details")
        row["updated_at"] = SEEN
        return []

    def _columns_of(self, statement: str) -> tuple:
        """Bare column names of a projection (qualifiers dropped, aliases kept)."""
        projection = statement[len("SELECT ") : statement.index(" FROM ")]
        columns = []
        for chunk in projection.split(","):
            token = chunk.strip()
            lowered = token.lower()
            if " as " in lowered:
                token = token[lowered.index(" as ") + len(" as ") :]  # the alias wins
            columns.append(token.rsplit(".", 1)[-1])
        return tuple(columns)

    def _select(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = self._columns_of(statement)
        if "AND resource_address =" in statement and "ORDER BY" not in statement:
            row = self.rows.get(self._key(params.get("workspace_id"), params.get("resource_address")))
            return [] if row is None else [tuple(row.get(column) for column in columns)]

        rows = sorted(self.rows.values(), key=lambda row: (row["workspace_id"], row["resource_address"]))
        for name in ("workspace_id", "project_id", "cloud_id", "cm_node"):
            wanted = params.get(name)
            if wanted:
                rows = [row for row in rows if str(row.get(name) or "") == str(wanted)]
        if params.get("address"):
            rows = [row for row in rows if row["resource_address"] == params["address"]]
        offset = int(params.get("offset") or 0)
        limit = int(params.get("limit") or 50)
        return [tuple(row.get(column) for column in columns) for row in rows[offset : offset + limit]]

    def _summary(self, workspace_id: Any) -> tuple:
        rows = list(self.rows.values())
        if workspace_id:
            rows = [row for row in rows if row["workspace_id"] == str(workspace_id)]
        return (
            len(rows),
            sum(1 for row in rows if row.get("cloud_id")),
            sum(1 for row in rows if row.get("arn")),
            sum(1 for row in rows if row.get("cm_node")),
            sum(1 for row in rows if row.get("cm_node_source") == "manual"),
            min((row["last_seen"] for row in rows), default=None),
        )

    # -- inspection ---------------------------------------------------------
    def inserts(self) -> List[Dict[str, Any]]:
        return [
            params
            for statement, params in zip(self.statements, self.params)
            if statement.startswith("INSERT INTO state_addresses")
        ]

    def seed(self, workspace_id: str, address: str, **overrides: Any) -> Dict[str, Any]:
        """Plant a row WITHOUT going through HTTP/extraction."""
        row = {
            "id": f"id-{address}",
            "workspace_id": workspace_id,
            "project_id": None,
            "resource_address": address,
            "resource_type": "aws_instance",
            "cloud_id": "i-seeded",
            "arn": None,
            "cm_node": None,
            "cm_node_source": "derived",
            "details": None,
            "first_seen": "2026-01-01T00:00:00+00:00",
            "last_seen": "2026-01-01T00:00:00+00:00",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        row.update(overrides)
        self.rows[self._key(workspace_id, address)] = row
        return row


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``WORKSPACE_ROOT`` at a scratch directory for one test."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture()
def adapter(monkeypatch: pytest.MonkeyPatch) -> FakeAddressAdapter:
    """Install the double as the process-wide adapter."""
    double = FakeAddressAdapter()
    monkeypatch.setattr(sa, "_adapter", lambda: double)
    return double


def plant(
    root: Path,
    name: str,
    *,
    state: Any = STATE_ONE_INSTANCE,
    with_hcl: bool = True,
    meta: Optional[Dict[str, Any]] = None,
    sim_marker: bool = False,
    sim_flag: bool = False,
) -> Path:
    """Create one sandbox directory, optionally populated like a real one."""
    workspace = root / name
    workspace.mkdir(parents=True, exist_ok=True)
    if with_hcl:
        (workspace / "main.tf").write_text("resource \"aws_instance\" \"web\" {}\n", encoding="utf-8")
    if state is not None:
        (workspace / "terraform.tfstate").write_text(json.dumps(state), encoding="utf-8")
    payload: Dict[str, Any] = dict(meta or {})
    if sim_flag:
        payload["sim"] = True
    if payload:
        (workspace / ".iacgenie-tofu.json").write_text(json.dumps(payload), encoding="utf-8")
    if sim_marker:
        (workspace / "sim_state.json").write_text("{}\n", encoding="utf-8")
    return workspace


def refresh(**kwargs: Any) -> Dict[str, Any]:
    return asyncio.run(sa.refresh_workspace_mappings(**kwargs))


def _statement_starting_with(adapter: FakeAddressAdapter, prefix: str) -> str:
    """Last statement the double saw that began with ``prefix``."""
    matching = [text for text in adapter.statements if text.startswith(prefix)]
    assert matching, f"the service never issued a statement beginning {prefix!r}"
    return matching[-1]


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_refresh_upserts_every_managed_instance(root, adapter):
    plant(root, "sess-alpha")

    result = refresh()

    assert result["workspaces"] == 1
    assert result["addresses_upserted"] == 1
    assert result["skipped"] == [] and result["errors"] == []
    stored = adapter.rows[(("sess-alpha"), "aws_instance.web[0]")]
    assert stored["cloud_id"] == "i-0abc"
    assert stored["cm_node"] == "web-alpha"


def test_the_upsert_statement_is_postgres_conflict_safe(root, adapter):
    plant(root, "sess-alpha")

    refresh()

    statement = _statement_starting_with(adapter, "INSERT INTO state_addresses")
    assert "ON CONFLICT (workspace_id, resource_address) DO UPDATE SET" in statement
    # The manual guard lives in SQL, not in Python: the refresh runs unsupervised.
    assert "CASE WHEN state_addresses.cm_node_source = 'manual'" in statement
    assert "COALESCE(EXCLUDED.project_id, state_addresses.project_id)" in statement


def test_bound_parameters_carry_the_extraction_evidence(root, adapter):
    plant(root, "sess-alpha", meta={"project_id": "proj-42"})

    refresh()

    params = adapter.inserts()[0]
    assert params["workspace_id"] == "sess-alpha"
    assert params["project_id"] == "proj-42"
    assert params["resource_address"] == "aws_instance.web[0]"
    assert params["resource_type"] == "aws_instance"
    assert params["cm_node_source"] == "derived"
    assert len(str(params["id"])) == 32  # uuid4().hex, matching the VARCHAR ids
    details = json.loads(params["details"])
    assert details["tags_name"] == "web-alpha"


def test_several_sandboxes_are_swept_in_one_pass(root, adapter):
    plant(root, "sess-alpha")
    plant(root, "sess-beta")

    result = refresh()

    assert result["workspaces"] == 2
    assert result["addresses_upserted"] == 2
    assert {key[0] for key in adapter.rows} == {"sess-alpha", "sess-beta"}


def test_project_attribution_comes_from_the_session_meta(root, adapter):
    plant(root, "sess-meta", meta={"project_id": "proj-clean"})
    plant(root, "sess-none")

    refresh()

    assert adapter.rows[(("sess-meta"), "aws_instance.web[0]")]["project_id"] == "proj-clean"
    # No meta means UNKNOWN attribution - never disguised as the session id.
    assert adapter.rows[(("sess-none"), "aws_instance.web[0]")]["project_id"] is None


def test_project_attributions_are_trimmed_and_scrubbed(root, adapter):
    """Same unsafe-character collapse ``services.state_backend`` applies.

    Separators survive on purpose (this value is a LABEL that is displayed and
    joined on, never a path); control characters, quotes and padding do not.
    """
    plant(root, "sess-evil", meta={"project_id": "  proj ect;DROP TABLES\n  "})

    refresh()

    stored = adapter.rows[(("sess-evil"), "aws_instance.web[0]")]["project_id"]
    assert stored == "proj-ect-DROP-TABLES"


def test_session_id_restricts_the_sweep_to_one_sandbox(root, adapter):
    plant(root, "sess-alpha")
    plant(root, "sess-beta")

    result = refresh(session_id="sess-beta")

    assert result["workspaces"] == 1
    assert set(adapter.rows) == {(("sess-beta"), "aws_instance.web[0]")}


# ---------------------------------------------------------------------------
# Skipping (reported, never fatal)
# ---------------------------------------------------------------------------


def test_sandbox_without_state_is_skipped_not_failed(root, adapter):
    plant(root, "sess-dry", state=None)

    result = refresh()

    assert result["workspaces"] == 0
    assert result["skipped"] == [{"workspace_id": "sess-dry", "reason": sa.SKIP_NO_STATE}]
    assert adapter.inserts() == []


def test_directory_that_is_not_an_opentofu_workspace_is_skipped(root, adapter):
    plant(root, "sess-nohcl", with_hcl=False)

    result = refresh()

    assert result["skipped"] == [
        {"workspace_id": "sess-nohcl", "reason": sa.SKIP_NOT_A_WORKSPACE}
    ]


def test_simulated_sandboxes_are_never_mapped(root, adapter):
    """Throwaway sim infra describes machines that never existed."""
    plant(root, "sess-marker", sim_marker=True)
    plant(root, "sess-flag", sim_flag=True)

    result = refresh()

    assert {entry["reason"] for entry in result["skipped"]} == {sa.SKIP_SIMULATED}
    assert adapter.inserts() == []


def test_unsafe_directory_names_are_refused(root, adapter):
    hostile = root / "..evil"
    hostile.mkdir()
    (hostile / "main.tf").write_text("# nope\n", encoding="utf-8")
    (hostile / "terraform.tfstate").write_text(json.dumps(STATE_ONE_INSTANCE), encoding="utf-8")

    result = refresh()

    assert result["workspaces"] == 0
    assert adapter.inserts() == []


def test_unsafe_requested_session_id_is_refused_before_touching_disk(root, adapter):
    plant(root, "sess-alpha")

    result = refresh(session_id="../../etc")

    assert result["workspaces"] == 0 and result["addresses_upserted"] == 0
    assert result["errors"][0]["error"] == sa.SKIP_UNSAFE_NAME
    assert adapter.inserts() == []


# ---------------------------------------------------------------------------
# The sacred invariant: a manual override outlives every refresh
# ---------------------------------------------------------------------------


def test_a_manual_cm_node_survives_a_later_refresh(root, adapter):
    plant(root, "sess-alpha")
    adapter.seed(
        "sess-alpha",
        "aws_instance.web[0]",
        cm_node="web-renamed-by-hand",
        cm_node_source="manual",
        details=json.dumps({"manual_set_by": "uid-operator"}),
    )

    refresh()

    stored = adapter.rows[(("sess-alpha"), "aws_instance.web[0]")]
    assert stored["cm_node"] == "web-renamed-by-hand"
    assert stored["cm_node_source"] == "manual"
    # Everything the state DID disclose is still refreshed around the override.
    assert stored["cloud_id"] == "i-0abc"
    assert stored["last_seen"] == SEEN


def test_a_derived_cm_node_IS_replaced_by_newer_state(root, adapter):
    plant(root, "sess-alpha")
    adapter.seed("sess-alpha", "aws_instance.web[0]", cm_node="stale-tag-name")

    refresh()

    stored = adapter.rows[(("sess-alpha"), "aws_instance.web[0]")]
    assert stored["cm_node"] == "web-alpha"
    assert stored["cm_node_source"] == "derived"


def test_rows_missing_from_the_newest_extraction_KEEP_THEIR_HISTORY(root, adapter):
    """Deletion would destroy the explanation for an address vanishing."""
    plant(root, "sess-alpha")
    adapter.seed("sess-alpha", "aws_instance.retired[0]", cloud_id="i-retired")

    refresh()

    retired = adapter.rows[(("sess-alpha"), "aws_instance.retired[0]")]
    assert retired["cloud_id"] == "i-retired"
    assert retired["last_seen"] == "2026-01-01T00:00:00+00:00"  # stale, but intact


# ---------------------------------------------------------------------------
# Degradation
# ---------------------------------------------------------------------------


def test_no_adapter_reports_database_unavailable(root, monkeypatch):
    plant(root, "sess-alpha")
    monkeypatch.setattr(sa, "_adapter", lambda: None)

    result = refresh()

    assert result == {"ok": False, "error": "DATABASE_UNAVAILABLE"}


def test_a_row_level_write_fault_is_reported_and_does_not_abort_the_sweep(root, adapter):
    plant(root, "sess-alpha")
    adapter.fail_upsert = RuntimeError('relation "state_addresses" does not exist')

    result = refresh()

    assert result["workspaces"] == 1
    assert result["addresses_upserted"] == 0
    assert result["errors"][0]["workspace_id"] == "sess-alpha"


# ---------------------------------------------------------------------------
# The manual override endpoint's service half
# ---------------------------------------------------------------------------


def test_setting_a_cm_node_stamps_the_actor_into_existing_evidence(root, adapter):
    adapter.seed(
        "sess-alpha",
        "aws_instance.web[0]",
        details=json.dumps({"public_ip": "52.1.2.3", "tags_name": "web-alpha"}),
    )

    view = asyncio.run(
        sa.set_manual_cm_node(
            adapter,
            workspace_id="sess-alpha",
            resource_address="aws_instance.web[0]",
            cm_node="web-alpha",
            actor="uid-operator",
        )
    )

    assert view["cm_node"] == "web-alpha"
    assert view["cm_node_source"] == "manual"
    details = view["details"]
    assert details["manual_set_by"] == "uid-operator"
    # MERGED, not clobbered: the extraction evidence rides along.
    assert details["public_ip"] == "52.1.2.3"
    assert details["tags_name"] == "web-alpha"


def test_an_unknown_address_gets_a_stub_claiming_only_the_human_fact(root, adapter):
    view = asyncio.run(
        sa.set_manual_cm_node(
            adapter,
            workspace_id="sess-alpha",
            resource_address="aws_instance.future[0]",
            cm_node="web-soon",
            actor="uid-operator",
        )
    )

    assert view["cm_node"] == "web-soon"
    assert view["cm_node_source"] == "manual"
    assert view["cloud_id"] is None and view["arn"] is None and view["resource_type"] is None
    assert "ON CONFLICT (workspace_id, resource_address)" in _statement_starting_with(
        adapter, "INSERT INTO state_addresses"
    )
    assert adapter.inserts()[-1]["cm_node_source"] == "manual"


def test_releasing_a_cm_node_hands_it_back_to_the_extractor(root, adapter):
    adapter.seed(
        "sess-alpha",
        "aws_instance.web[0]",
        cm_node="hand-made",
        cm_node_source="manual",
        details=json.dumps({"manual_set_by": "uid-operator", "tags_name": "web-alpha"}),
    )

    view = asyncio.run(
        sa.set_manual_cm_node(
            adapter,
            workspace_id="sess-alpha",
            resource_address="aws_instance.web[0]",
            cm_node=None,
            actor="uid-operator",
        )
    )

    assert view["cm_node"] is None
    assert view["cm_node_source"] == "derived"
    # The undo removes the actor stamp; unrelated evidence stays.
    assert "manual_set_by" not in view["details"]
    assert view["details"]["tags_name"] == "web-alpha"


def test_release_then_refresh_lets_tags_fill_the_name_again(root, adapter):
    adapter.seed("sess-alpha", "aws_instance.web[0]", cm_node="hand-made", cm_node_source="manual")
    plant(root, "sess-alpha")

    asyncio.run(
        sa.set_manual_cm_node(
            adapter,
            workspace_id="sess-alpha",
            resource_address="aws_instance.web[0]",
            cm_node=None,
            actor="uid-operator",
        )
    )
    refresh()

    stored = adapter.rows[(("sess-alpha"), "aws_instance.web[0]")]
    assert stored["cm_node"] == "web-alpha"
    assert stored["cm_node_source"] == "derived"


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def test_filters_travel_as_parameters_and_never_as_sql_text(root, adapter):
    plant(root, "sess-alpha")
    refresh()

    rows = asyncio.run(sa.list_mappings(adapter, workspace_id="sess-alpha", address="aws_instance.web[0]"))

    assert len(rows) == 1
    statement = [
        text for text in adapter.statements if "ORDER BY workspace_id, resource_address" in text
    ][-1]
    assert "sess-alpha" not in statement and "aws_instance.web[0]" not in statement
    assert adapter.params[-1]["workspace_id"] == "sess-alpha"


def test_mapping_views_decode_details_and_iso_dates(root, adapter):
    adapter.seed(
        "sess-alpha",
        "aws_instance.web[0]",
        details=json.dumps({"tags_name": "web-alpha"}),
        last_seen="2026-02-01T00:00:00",
    )

    rows = asyncio.run(sa.list_mappings(adapter, workspace_id="sess-alpha"))

    assert rows[0]["details"] == {"tags_name": "web-alpha"}
    assert rows[0]["last_seen"].startswith("2026-02-01")


def test_limits_are_clamped_rather_than_rejected(root, adapter):
    plant(root, "sess-alpha")
    refresh()

    asyncio.run(sa.list_mappings(adapter, limit=10_000))
    assert adapter.params[-1]["limit"] == sa.MAX_LIMIT

    asyncio.run(sa.list_mappings(adapter, limit=-5))
    assert adapter.params[-1]["limit"] == sa.MIN_LIMIT

    asyncio.run(sa.list_mappings(adapter, limit="banana", offset="-3"))
    assert adapter.params[-1]["limit"] == sa.DEFAULT_LIMIT
    assert adapter.params[-1]["offset"] == 0


def test_corrupt_details_cells_degrade_to_empty_evidence(root, adapter):
    adapter.seed("sess-alpha", "aws_instance.web[0]", details="{not json")

    rows = asyncio.run(sa.list_mappings(adapter, workspace_id="sess-alpha"))

    assert rows[0]["details"] == {}


def test_summary_counts_coverage_and_manual_overrides(root, adapter):
    adapter.seed("sess-alpha", "aws_instance.a[0]", cloud_id="i-a", arn="arn:a", cm_node="a")
    adapter.seed(
        "sess-alpha", "aws_instance.b[0]", cloud_id=None, arn=None,
        cm_node="b", cm_node_source="manual",
    )
    adapter.seed("sess-alpha", "aws_instance.c[0]", cloud_id=None, arn=None, cm_node=None)

    summary = asyncio.run(sa.summarize_mappings(adapter, workspace_id="sess-alpha"))

    assert summary["total"] == 3
    assert summary["with_cloud_id"] == 1
    assert summary["with_arn"] == 1
    assert summary["with_cm_node"] == 2
    assert summary["manual_overrides"] == 1
    assert summary["oldest_last_seen"]


# ---------------------------------------------------------------------------
# Correlation
# ---------------------------------------------------------------------------


class CorrelationAdapter(FakeAddressAdapter):
    """Adds a ``drift_events`` LEFT JOIN over whatever is in the store."""

    def __init__(self) -> None:
        super().__init__()
        self.events: List[Dict[str, Any]] = []

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        if statement.startswith("SELECT de.id"):
            self.statements.append(statement)
            self.params.append(dict(params))
            columns = self._columns_of(statement)
            rows = []
            for event in self.events:
                if params.get("workspace_id") and event["workspace_id"] != params["workspace_id"]:
                    continue
                if params.get("status") and event["status"] != params["status"]:
                    continue
                address = self.rows.get(self._key(event["workspace_id"], event["resource_address"]))
                joined = dict(event)
                joined.update(
                    {
                        "address_id": address["id"] if address else None,
                        "cloud_id": address["cloud_id"] if address else None,
                        "arn": address["arn"] if address else None,
                        "cm_node": address["cm_node"] if address else None,
                        "cm_node_source": address["cm_node_source"] if address else None,
                    }
                )
                rows.append(tuple(joined.get(column) for column in columns))
            return rows
        return super()._handle(sql, params)


def _event(address: Optional[str], **overrides: Any) -> Dict[str, Any]:
    event = {
        "id": f"evt-{address}",
        "workspace_id": "sess-alpha",
        "project_id": "proj-alpha",
        "source": "tofu",
        "scan_id": "scan-1",
        "resource_address": address,
        "action": "update",
        "severity": "medium",
        "status": "open",
        "detected_at": "2026-03-01T12:00:00+00:00",
    }
    event.update(overrides)
    return event


def test_correlation_answers_which_arn_and_which_cm_node():
    adapter = CorrelationAdapter()
    adapter.seed("sess-alpha", "aws_instance.web[0]", cloud_id="i-0abc", cm_node="web-alpha")
    adapter.events = [
        _event("aws_instance.web[0]"),
        _event("aws_instance.gone[0]"),
        _event(None),  # the aggregate event: attributed, not located
    ]

    rows = asyncio.run(sa.correlate_drift_events(adapter, workspace_id="sess-alpha"))

    by_address = {row["resource_address"]: row for row in rows}
    assert by_address["aws_instance.web[0]"]["correlated"] is True
    assert by_address["aws_instance.web[0]"]["arn"] is None
    assert by_address["aws_instance.web[0]"]["cm_node"] == "web-alpha"
    # Renamed / removed / aggregate: NULL identity, and the flags say so.
    assert by_address["aws_instance.gone[0]"]["correlated"] is False
    assert by_address[None]["correlated"] is False
    assert by_address[None]["cloud_id"] is None


def test_correlation_join_is_a_single_left_join_on_both_identity_halves():
    adapter = CorrelationAdapter()

    asyncio.run(sa.correlate_drift_events(adapter, workspace_id="sess-alpha"))

    statement = [text for text in adapter.statements if text.startswith("SELECT de.id")][-1]
    assert "LEFT JOIN state_addresses sa" in statement
    assert "sa.workspace_id = de.workspace_id" in statement
    assert "sa.resource_address = de.resource_address" in statement
    assert "ORDER BY de.detected_at DESC" in statement


def test_unknown_drift_status_is_refused_rather_than_returning_nothing():
    adapter = CorrelationAdapter()

    with pytest.raises(sa.UnknownStatus):
        asyncio.run(sa.correlate_drift_events(adapter, status="bogus"))

    assert adapter.statements == []  # refused BEFORE hitting the database
