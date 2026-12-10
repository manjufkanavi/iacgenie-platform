# SPDX-License-Identifier: MPL-2.0
"""F2.3 state versions - pure-unit tests (no MinIO, no DB, no network).

Strategy cloned from ``tests/unit/test_state_backend.py`` and
``tests/unit/test_state_router_backends.py``: the two external systems are
replaced by RECORDING DOUBLETS and the clock is FIXED DATETIMES, so every
assertion is about the POLICY this feature encodes - sequence density, the
typed-confirmation gate, the lock refusal, the retention arithmetic - and never
about a real bucket or a real PostgreSQL.

Seams swapped (all of them module attributes, never the code under test):

  * ``state_backend._minio_client``  -> :class:`FakeMinio` (in-memory objects);
  * ``state_backend._adapter``       -> :class:`FakeAdapter` (in-memory ledger);
  * ``state_backend.enabled``        -> forced True/False per test;
  * ``state_backend.state_backend_service`` -> a canned backend-row provider;
  * the router's ``state_versions.state_versions_service`` -> a recorder double.

Referencing the storage through the F2.1 module (instead of copying its helpers)
is what makes ONE swap serve both features - the same discipline the routers use.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_versions.py -q
"""

import io
import sys
import tarfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.state as state_router  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import state_backend, state_versions  # noqa: E402
from services.state_versions import (  # noqa: E402
    TRIGGER_APPLY,
    TRIGGER_MANUAL,
    TRIGGER_PRE_RESTORE,
    VERSIONS_SUBDIR,
    StateVersionsService,
    lock_key_for,
    retention_days,
    retention_months,
    utcnow_naive,
)

PROJECT = "proj-42"
PROJECT_NAME = "Web stack"
PREFIX = "iacgenie/states"
BUCKET = "state"
NOW = datetime(2026, 3, 31, 12, 0, 0)

ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
EDITOR = {"uid": "uid-editor", "email": "editor@example.com", "role": "editor"}


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeResponse:
    """Minimal ``urllib3``-alike: read() once, close() politely."""

    def __init__(self, payload: bytes) -> None:
        self._buffer = io.BytesIO(payload)

    def read(self) -> bytes:
        return self._buffer.read()

    def close(self) -> None:
        self._buffer.close()


class FakeStat:
    def __init__(self, last_modified: datetime) -> None:
        self.last_modified = last_modified


class FakeObject:
    def __init__(self, name: str, last_modified: datetime) -> None:
        self.object_name = name
        self.last_modified = last_modified


class MissingObject(Exception):
    """Stand-in for ``minio.error.S3Error`` (404)."""


class FakeMinio:
    """In-memory S3: objects, listings, server-side copies and deletions."""

    def __init__(self) -> None:
        self.objects: Dict[tuple, bytes] = {}
        self.modified: Dict[tuple, datetime] = {}
        #: Ordered journal - the ORDER of operations is a safety property here.
        self.ops: List[Dict[str, Any]] = []

    # -- reads ---------------------------------------------------------------
    def _require(self, bucket: str, key: str) -> bytes:
        if (bucket, key) not in self.objects:
            raise MissingObject(f"{bucket}/{key}")
        return self.objects[(bucket, key)]

    def get_object(self, bucket: str, key: str) -> FakeResponse:
        self.ops.append({"op": "get", "bucket": bucket, "key": key})
        return FakeResponse(self._require(bucket, key))

    def head_object(self, bucket: str, key: str) -> Any:
        self.ops.append({"op": "head", "bucket": bucket, "key": key})
        self._require(bucket, key)
        return FakeStat(self.modified.get((bucket, key), NOW))

    def stat_object(self, bucket: str, key: str) -> FakeStat:
        self._require(bucket, key)
        return FakeStat(self.modified.get((bucket, key), NOW))

    def list_objects(self, bucket: str, prefix: str = "", recursive: bool = False) -> Iterator[FakeObject]:
        self.ops.append({"op": "list", "bucket": bucket, "prefix": prefix})
        for (obj_bucket, key), seen in sorted(self.modified.items()):
            if obj_bucket != bucket or not key.startswith(prefix):
                continue
            yield FakeObject(key, seen)

    # -- writes --------------------------------------------------------------
    def put_object(
        self, bucket: str, key: str, data: Any, length: Optional[int] = None, **_: Any
    ) -> None:
        payload = data.read() if hasattr(data, "read") else bytes(data)
        self.objects[(bucket, key)] = payload
        self.modified[(bucket, key)] = utcnow_naive()
        self.ops.append({"op": "put", "bucket": bucket, "key": key, "length": length})

    def copy_object(
        self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str
    ) -> None:
        self.ops.append({"op": "copy", "src": f"{src_bucket}/{src_key}", "dst": f"{dst_bucket}/{dst_key}"})
        self.objects[(dst_bucket, dst_key)] = self._require(src_bucket, src_key)
        self.modified[(dst_bucket, dst_key)] = utcnow_naive()

    def remove_object(self, bucket: str, key: str) -> None:
        self.ops.append({"op": "remove", "bucket": bucket, "key": key})
        self.objects.pop((bucket, key), None)
        self.modified.pop((bucket, key), None)

    # -- test helpers --------------------------------------------------------
    def seed(self, key: str, payload: bytes = b'{"serial":1}', when: Optional[datetime] = None) -> None:
        self.objects[(BUCKET, key)] = payload
        self.modified[(BUCKET, key)] = when or (utcnow_naive() - timedelta(minutes=1))

    def verbs(self) -> List[str]:
        return [str(op["op"]) for op in self.ops]


class UniqueViolation(Exception):
    """Stand-in for ``psycopg.IntegrityError`` on ``uq_state_versions_seq``."""


class FakeAdapter:
    """In-memory ``state_versions`` ledger speaking the house SQL dialect."""

    def __init__(
        self,
        projects: Optional[Dict[str, str]] = None,
        rows: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.projects = dict(projects if projects is not None else {PROJECT: PROJECT_NAME})
        self.rows: List[Dict[str, Any]] = list(rows or [])
        self.calls: List[Dict[str, Any]] = []
        #: Flipped by a test to prove the retry-once path really retries.
        self.fail_next_insert = False

    # -- driver surface ------------------------------------------------------
    def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Any]:
        self.calls.append({"verb": "select", "sql": " ".join(sql.split())})
        return self._dispatch(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Any]:
        self.calls.append({"verb": "write", "sql": " ".join(sql.split())})
        return self._dispatch(sql, params or {})

    # -- interpretation ------------------------------------------------------
    def _dispatch(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        flat = " ".join(sql.split())
        if "COALESCE(MAX(version_seq)" in flat:
            project_id = params.get("project_id")
            highest = max(
                (int(row["version_seq"]) for row in self.rows if row["project_id"] == project_id),
                default=0,
            )
            return [{"coalesce": highest + 1}]
        if flat.startswith("INSERT INTO state_versions"):
            if self.fail_next_insert:
                self.fail_next_insert = False
                raise UniqueViolation("duplicate key value violates unique constraint")
            clash = [
                row
                for row in self.rows
                if row["project_id"] == params["project_id"]
                and row["version_seq"] == params["version_seq"]
            ]
            if clash:
                raise UniqueViolation("duplicate key value violates unique constraint")
            self.rows.append(dict(params))
            return []
        if "FROM projects" in flat:
            name = self.projects.get(str(params.get("project_id")))
            return [] if name is None else [{"name": name}]
        if "WHERE id = %(id)s AND project_id" in flat:
            return [
                dict(row)
                for row in self.rows
                if row["id"] == params["id"] and row["project_id"] == params["project_id"]
            ]
        if "ORDER BY version_seq DESC" in flat:
            selected = [row for row in self.rows if row["project_id"] == params["project_id"]]
            selected.sort(key=lambda row: int(row["version_seq"]), reverse=True)
            return [dict(row) for row in selected[: int(params.get("limit") or 100)]]
        if "WHERE retained_until IS NOT NULL" in flat:
            return [dict(row) for row in self.rows if row.get("retained_until") is not None]
        if "WHERE is_archive = TRUE" in flat:
            return [dict(row) for row in self.rows if row.get("is_archive")]
        if flat.startswith("DELETE FROM state_versions"):
            self.rows = [row for row in self.rows if row["id"] != params["id"]]
            return []
        if flat.startswith("UPDATE state_versions"):
            for row in self.rows:
                if row["id"] == params["id"]:
                    row["is_archive"] = True
                    row["retained_until"] = None
            return []
        raise AssertionError(f"FakeAdapter received unexpected SQL: {flat}")

    # -- helpers -------------------------------------------------------------
    def add_row(
        self,
        *,
        project_id: str = PROJECT,
        version_seq: int,
        created_at: datetime,
        object_key: str,
        sha256: str = "a" * 64,
        triggered_by: str = TRIGGER_APPLY,
        session_id: Optional[str] = "sess-1",
        retained_until: Optional[datetime] = None,
        is_archive: bool = False,
    ) -> Dict[str, Any]:
        row = {
            "id": f"{project_id}-v{version_seq}",
            "project_id": project_id,
            "session_id": session_id,
            "version_seq": version_seq,
            "bucket": BUCKET,
            "object_key": object_key,
            "sha256": sha256,
            "size_bytes": 12,
            "triggered_by": triggered_by,
            "actor_uid": None,
            "is_archive": is_archive,
            "retained_until": retained_until,
            "created_at": created_at,
        }
        self.rows.append(row)
        return row


class FakeBackendService:
    """Supplies the F2.1 ``project_state_backends`` row (or admits there is none)."""

    def __init__(self, rows: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        self.rows = rows if rows is not None else {PROJECT: _backend_row(PROJECT)}

    async def get_project_setting(self, project_id: str) -> Dict[str, Any]:
        return dict(self.rows.get(str(project_id), {}))


def _backend_row(project_id: str, *, enabled: bool = True) -> Dict[str, Any]:
    return {
        "project_id": project_id,
        "name": PROJECT_NAME,
        "enabled": enabled,
        "bucket": BUCKET,
        "key_prefix": PREFIX,
        "created_at": None,
        "updated_at": None,
    }


def live_key(session_id: str = "sess-1", project_id: str = PROJECT) -> str:
    return state_backend.state_key(project_id, session_id, PREFIX)


@pytest.fixture
def minio(monkeypatch: pytest.MonkeyPatch) -> FakeMinio:
    client = FakeMinio()
    monkeypatch.setattr(state_backend, "_minio_client", lambda: client)
    return client


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> FakeAdapter:
    instance = FakeAdapter()
    monkeypatch.setattr(state_backend, "_adapter", lambda: instance)
    return instance


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> StateVersionsService:
    """A service with remote state ON and one provisioned project."""
    monkeypatch.setattr(state_backend, "enabled", lambda: True)
    monkeypatch.setattr(
        state_backend, "state_backend_service", FakeBackendService(), raising=False
    )
    return StateVersionsService()


# ---------------------------------------------------------------------------
# 7. Lock-key derivation (PINNED empirically - see the function's docstring)
# ---------------------------------------------------------------------------


def test_lock_key_derives_the_observed_tflock_suffix():
    """``<state key>.tflock`` - verified against a real tofu apply, not guessed."""
    assert lock_key_for("iacgenie/states/proj-42/sess-1.tfstate") == (
        "iacgenie/states/proj-42/sess-1.tfstate.tflock"
    )


def test_lock_key_is_idempotent_and_blanks_out_on_empty_input():
    already = "a/b.tfstate.tflock"

    assert lock_key_for(already) == already
    assert lock_key_for("") == ""
    assert lock_key_for(None) == ""  # type: ignore[arg-type]


def test_lock_status_reads_the_parsed_holder_defensively(minio: FakeMinio, service: StateVersionsService):
    """Modern OpenTofu hoists Who/Version to the top level; older nests them."""
    minio.seed(
        lock_key_for(live_key()),
        b'{"ID":"abc","Operation":"OperationTypeApply","Info":"","Who":"ana@host",'
        b'"Version":"1.12.0","Created":"2026-03-31T11:00:00Z","Path":"state/k"}',
    )

    status = service.lock_status(PROJECT)

    assert status["locked"] is True
    assert status["holder"]["who"] == "ana@host"
    assert status["holder"]["version"] == "1.12.0"
    assert status["raw"] is not None

    minio.objects[(BUCKET, lock_key_for(live_key()))] = b'{"Info":{"Who":"bo@host","Version":"1.9"}}'
    legacy = service.lock_status(PROJECT)
    assert legacy["holder"]["who"] == "bo@host"  # nested generation tolerated


def test_lock_status_survives_an_unparsable_body(minio: FakeMinio, service: StateVersionsService):
    minio.seed(lock_key_for(live_key()), b"not-json-at-all")

    status = service.lock_status(PROJECT)

    assert status["locked"] is True
    assert status["holder"] is None
    assert status["raw"] == "not-json-at-all"


def test_lock_status_is_false_when_nothing_holds_the_state(minio: FakeMinio, service: StateVersionsService):
    minio.seed(live_key())

    status = service.lock_status(PROJECT)

    assert status == {
        "locked": False,
        "lock_key": None,
        "holder": None,
        "raw": None,
        "last_modified": None,
        "bucket": BUCKET,
        "project_id": PROJECT,
    }


# ---------------------------------------------------------------------------
# 1 + 2. Capture: dense per-project sequences, honest no-ops
# ---------------------------------------------------------------------------


def test_capture_increments_version_seq_per_project_independently(
    service: StateVersionsService,
    adapter: FakeAdapter,
    minio: FakeMinio,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter.projects[PROJECT] = PROJECT_NAME
    adapter.projects["proj-7"] = "Other stack"
    # BOTH projects are provisioned: an unprovisioned one has no remote state to
    # snapshot, which is a different test's business.
    monkeypatch.setattr(
        state_backend,
        "state_backend_service",
        FakeBackendService(rows={PROJECT: _backend_row(PROJECT), "proj-7": _backend_row("proj-7")}),
        raising=False,
    )
    minio.seed(live_key("sess-a", PROJECT))
    minio.seed(live_key("sess-b", PROJECT))
    minio.seed(live_key("sess-x", "proj-7"), b'{"serial":9}')

    first = await_wrap(
        service.capture_snapshot(
            project_id=PROJECT, session_id="sess-a", triggered_by=TRIGGER_APPLY
        )
    )
    other = await_wrap(
        service.capture_snapshot(
            project_id="proj-7", session_id="sess-x", triggered_by=TRIGGER_APPLY
        )
    )
    second = await_wrap(
        service.capture_snapshot(
            project_id=PROJECT, session_id="sess-b", triggered_by=TRIGGER_MANUAL,
            actor_uid="uid-editor",
        )
    )

    assert [first["version_seq"], second["version_seq"]] == [1, 2]
    assert other["version_seq"] == 1  # other projects have their OWN sequence
    assert first["triggered_by"] == TRIGGER_APPLY and first["actor_uid"] is None
    assert second["triggered_by"] == TRIGGER_MANUAL and second["actor_uid"] == "uid-editor"
    # Objects land UNDER _versions/, never beside the live state.
    assert all(f"/{VERSIONS_SUBDIR}/" in row["object_key"] for row in (first, second, other))
    # Different sandboxes, different bytes -> different digests, both well formed.
    assert len(first["sha256"]) == 64 and len(second["sha256"]) == 64
    assert (BUCKET, first["object_key"]) in minio.objects


def test_capture_retries_once_when_the_sequence_race_loses(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    minio.seed(live_key())
    adapter.fail_next_insert = True

    row = await_wrap(
        service.capture_snapshot(
            project_id=PROJECT, session_id="sess-1", triggered_by=TRIGGER_APPLY
        )
    )

    assert row is not None
    assert row["version_seq"] == 1
    assert sum(1 for call in adapter.calls if call["verb"] == "write") == 2


@pytest.mark.parametrize(
    "scenario",
    ["disabled", "no_row", "row_disabled", "no_live_object", "no_adapter", "bad_trigger"],
)
def test_capture_returns_none_instead_of_raising(
    scenario: str,
    minio: FakeMinio,
    adapter: FakeAdapter,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(state_backend, "enabled", lambda: scenario != "disabled")
    if scenario == "no_row":
        monkeypatch.setattr(
            state_backend, "state_backend_service", FakeBackendService(rows={}), raising=False
        )
    elif scenario == "row_disabled":
        monkeypatch.setattr(
            state_backend,
            "state_backend_service",
            FakeBackendService(rows={PROJECT: _backend_row(PROJECT, enabled=False)}),
            raising=False,
        )
    elif scenario == "no_adapter":
        monkeypatch.setattr(state_backend, "_adapter", lambda: None)
    trigger = "telepathy" if scenario == "bad_trigger" else TRIGGER_APPLY
    if scenario != "no_live_object":
        minio.seed(live_key())

    row = await_wrap(
        StateVersionsService().capture_snapshot(
            project_id=PROJECT, session_id="sess-1", triggered_by=trigger
        )
    )

    assert row is None
    assert adapter.rows == []


def test_capture_prefers_the_explicit_live_key(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    """A restore knows exactly which object it is banking - no listing games."""
    minio.seed("somewhere/else/live.tfstate", b'{"serial":"chosen"}')
    minio.seed(live_key(), b'{"serial":"decoy"}')

    row = await_wrap(
        service.capture_snapshot(
            project_id=PROJECT,
            session_id=None,
            triggered_by=TRIGGER_PRE_RESTORE,
            live_key="somewhere/else/live.tfstate",
        )
    )

    assert row is not None
    assert minio.objects[(BUCKET, row["object_key"])] == b'{"serial":"chosen"}'


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def test_list_versions_flags_rows_whose_bytes_are_gone(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    # Horizons are compared against the WALL CLOCK (list_versions has no injected
    # clock), so the fixtures are aged from it rather than from the frozen NOW.
    clock = utcnow_naive()
    adapter.add_row(
        version_seq=1,
        created_at=clock - timedelta(days=1),
        object_key="iacgenie/states/_versions/proj-42/20260330T000000Z-sess-1.tfstate",
        retained_until=clock + timedelta(days=29),
    )
    adapter.add_row(
        version_seq=2,
        created_at=clock,
        object_key="iacgenie/states/_versions/proj-42/20260331T000000Z-sess-1.tfstate",
        retained_until=clock + timedelta(days=30),
    )
    minio.seed("iacgenie/states/_versions/proj-42/20260330T000000Z-sess-1.tfstate")

    versions = await_wrap(service.list_versions(PROJECT))

    assert [row["version_seq"] for row in versions] == [2, 1]  # newest first
    assert [row["present_in_storage"] for row in versions] == [False, True]
    assert set(versions[0]) >= {
        "id",
        "version_seq",
        "created_at",
        "triggered_by",
        "actor_uid",
        "is_archive",
        "retained_until",
        "size_bytes",
        "sha256",
        "object_key",
        "present_in_storage",
    }


def test_list_versions_hides_expired_rows_unless_asked(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    adapter.add_row(
        version_seq=1,
        created_at=NOW - timedelta(days=40),
        object_key="k1",
        retained_until=NOW - timedelta(days=1),
    )
    adapter.add_row(
        version_seq=2,
        created_at=NOW,
        object_key="k2",
        retained_until=None,
        is_archive=True,
    )

    visible = await_wrap(service.list_versions(PROJECT))
    everything = await_wrap(service.list_versions(PROJECT, include_expired=True))

    assert [row["version_seq"] for row in visible] == [2]
    assert [row["version_seq"] for row in everything] == [2, 1]


# ---------------------------------------------------------------------------
# 3 + 4 + 5. Restore: confirmation, lock refusal, pre-restore safety net
# ---------------------------------------------------------------------------


def _seeded_restore_fixture(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
) -> Dict[str, Any]:
    """One live state, one stored version to roll back to."""
    minio.seed(live_key(), b'{"serial":"current"}')
    row = adapter.add_row(
        version_seq=1,
        created_at=NOW - timedelta(hours=2),
        object_key="iacgenie/states/_versions/proj-42/20260331T100000Z-sess-1.tfstate",
        sha256=__import__("hashlib").sha256(b'{"serial":"old"}').hexdigest(),
        retained_until=NOW + timedelta(days=29),
    )
    minio.seed(row["object_key"], b'{"serial":"old"}')
    return row


def test_restore_rejects_any_confirmation_that_is_not_byte_identical(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    _seeded_restore_fixture(service, adapter, minio)

    for typed in ("web stack", "WEB STACK", f" {PROJECT_NAME}", f"{PROJECT_NAME} ", "wrong name"):
        with pytest.raises(ValueError) as excinfo:
            await_wrap(
                service.restore_version(
                    project_id=PROJECT,
                    version_id=f"{PROJECT}-v1",
                    confirm_project_name=typed,
                    actor_uid="uid-editor",
                )
            )
        assert excinfo.value.args[0] == state_versions.ERROR_CONFIRMATION_MISMATCH
    assert "copy" not in minio.verbs()  # nothing was overwritten


def test_restore_refuses_while_a_lock_is_held(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    row = _seeded_restore_fixture(service, adapter, minio)
    minio.seed(lock_key_for(live_key()))

    with pytest.raises(ValueError) as excinfo:
        await_wrap(
            service.restore_version(
                project_id=PROJECT,
                version_id=row["id"],
                confirm_project_name=PROJECT_NAME,
                actor_uid="uid-editor",
            )
        )

    assert excinfo.value.args[0] == state_versions.ERROR_LOCKED
    assert "copy" not in minio.verbs()  # never restore under a live apply


def test_restore_banks_a_pre_restore_backup_BEFORE_copying(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    row = _seeded_restore_fixture(service, adapter, minio)

    result = await_wrap(
        service.restore_version(
            project_id=PROJECT,
            version_id=row["id"],
            confirm_project_name=PROJECT_NAME,
            actor_uid="uid-editor",
        )
    )

    assert result["restored"] is True
    assert result["sha256"] == row["sha256"]
    assert minio.objects[(BUCKET, live_key())] == b'{"serial":"old"}'
    # The banked copy holds the state that was JUST OVERWRITTEN-worthy.
    assert result["backup_version"] is not None
    backup_row = next(r for r in adapter.rows if r["triggered_by"] == TRIGGER_PRE_RESTORE)
    assert minio.objects[(BUCKET, backup_row["object_key"])] == b'{"serial":"current"}'
    # ORDER: the backup object exists before the rollback copy happens.
    ops = minio.verbs()
    assert ops.index("put") < ops.index("copy")


def test_restore_verifies_the_checksum_it_just_wrote(
    service: StateVersionsService,
    adapter: FakeAdapter,
    minio: FakeMinio,
    monkeypatch: pytest.MonkeyPatch,
):
    row = _seeded_restore_fixture(service, adapter, minio)
    monkeypatch.setattr(StateVersionsService, "_fetch_digest", staticmethod(lambda *_, **__: ""))

    with pytest.raises(RuntimeError) as excinfo:
        await_wrap(
            service.restore_version(
                project_id=PROJECT,
                version_id=row["id"],
                confirm_project_name=PROJECT_NAME,
                actor_uid="uid-editor",
            )
        )

    assert excinfo.value.args[0] == state_versions.ERROR_VERIFICATION_FAILED


def test_restore_of_an_unknown_or_foreign_version_is_a_not_found(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    _seeded_restore_fixture(service, adapter, minio)

    with pytest.raises(ValueError) as excinfo:
        await_wrap(
            service.restore_version(
                project_id=PROJECT,
                version_id="does-not-exist",
                confirm_project_name=PROJECT_NAME,
                actor_uid="uid-editor",
            )
        )
    assert excinfo.value.args[0] == state_versions.ERROR_VERSION_NOT_FOUND

    with pytest.raises(ValueError) as excinfo:
        await_wrap(
            service.restore_version(
                project_id="proj-stranger",
                version_id=f"{PROJECT}-v1",
                confirm_project_name=PROJECT_NAME,
                actor_uid="uid-editor",
            )
        )
    assert excinfo.value.args[0] in {
        state_versions.ERROR_VERSION_NOT_FOUND,
        state_versions.ERROR_PROJECT_NOT_FOUND,
    }


def test_restore_refuses_when_the_snapshot_was_already_pruned(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    row = _seeded_restore_fixture(service, adapter, minio)
    minio.remove_object(BUCKET, row["object_key"])  # retention got there first

    with pytest.raises(ValueError) as excinfo:
        await_wrap(
            service.restore_version(
                project_id=PROJECT,
                version_id=row["id"],
                confirm_project_name=PROJECT_NAME,
                actor_uid="uid-editor",
            )
        )

    assert excinfo.value.args[0] == state_versions.ERROR_VERSION_NOT_FOUND


# ---------------------------------------------------------------------------
# Force-unlock (mechanics; policy + audit live in the router)
# ---------------------------------------------------------------------------


def test_force_unlock_removes_the_lock_and_reports_the_previous_holder(
    service: StateVersionsService, minio: FakeMinio
):
    minio.seed(live_key())
    minio.seed(
        lock_key_for(live_key()),
        b'{"ID":"xyz","Who":"ana@host","Version":"1.12.0","Created":"2026-03-31T11:00:00Z"}',
    )

    result = service.force_unlock(PROJECT, admin_uid="uid-admin", reason="wedged after crash")

    assert result["unlocked"] is True
    assert result["removed_key"] == lock_key_for(live_key())
    assert result["previous_holder"]["who"] == "ana@host"
    assert (BUCKET, lock_key_for(live_key())) not in minio.objects


def test_force_unlock_is_idempotent_when_nothing_is_locked(
    service: StateVersionsService, minio: FakeMinio
):
    minio.seed(live_key())

    result = service.force_unlock(PROJECT, admin_uid="uid-admin", reason="nothing was stuck")

    assert result["unlocked"] is False
    assert result["removed_key"] is None
    assert "remove" not in minio.verbs()


# ---------------------------------------------------------------------------
# DR bundle
# ---------------------------------------------------------------------------


def test_export_bundle_streams_a_tarball_with_manifest_state_and_readme(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    row = _seeded_restore_fixture(service, adapter, minio)

    chunks, filename, manifest = await_wrap(service.export_bundle(PROJECT, row["id"]))
    blob = io.BytesIO(b"".join(list(chunks)))

    assert filename.endswith(".tfstate.tar.gz")
    assert manifest["version_seq"] == 1
    assert manifest["sha256"] == row["sha256"]
    # Credentials never travel in the manifest, only coordinates.
    assert "access_key" not in str(manifest).lower()
    assert "secret" not in str(manifest).lower()

    with tarfile.open(fileobj=blob, mode="r:gz") as archive:
        names = archive.getnames()
        assert names == ["manifest.json", "terraform.tfstate", "README.txt"]
        state = archive.extractfile("terraform.tfstate").read()
        assert state == b'{"serial":"old"}'
        assert b"tofu init -reconfigure" in archive.extractfile("README.txt").read()


def test_export_bundle_of_an_unknown_version_raises_not_found(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    with pytest.raises(ValueError) as excinfo:
        await_wrap(service.export_bundle(PROJECT, "nope"))

    assert excinfo.value.args[0] == state_versions.ERROR_VERSION_NOT_FOUND


# ---------------------------------------------------------------------------
# 6. Retention arithmetic (parametrized across month boundaries)
# ---------------------------------------------------------------------------


def _retention_case(adapter: FakeAdapter, moments: datetime, spec: List[tuple]) -> None:
    """Age fixtures against the MOMENTS the cleanup is told to evaluate."""
    for index, (age, tag) in enumerate(spec, start=1):
        created = moments - age
        adapter.add_row(
            version_seq=index,
            created_at=created,
            object_key=f"k/{tag}-{index}.tfstate",
            retained_until=created + timedelta(days=retention_days()),
        )


@pytest.mark.parametrize(
    "moments,spec,expected_deleted,expected_archived",
    [
        # Inside the daily window: nothing moves.
        (NOW, [(timedelta(days=1), "fresh"), (timedelta(days=29), "young")], 0, 0),
        # Past the daily window: one anchor per calendar month, siblings pruned.
        (
            NOW,
            [
                (timedelta(days=31), "feb-a"),   # 2026-02-28 -> February anchor
                (timedelta(days=40), "feb-b"),   # 2026-02-19 -> February sibling
                (timedelta(days=60), "jan"),     # 2026-01-30 -> January anchor
                (timedelta(days=75), "jan-b"),   # 2026-01-15 -> January sibling
            ],
            2,
            2,
        ),
        # Year boundary: 31 days before 31 Jan is December of the PRIOR year.
        (
            datetime(2026, 1, 31, 12, 0, 0),
            [(timedelta(days=31), "dec-a"), (timedelta(days=35), "dec-b")],
            1,
            1,
        ),
        # Leap-year edge: 29 Feb survives a "minus one month" clamp.
        (
            datetime(2024, 3, 30, 12, 0, 0),
            [(timedelta(days=31), "leap")],  # 2024-02-28
            0,
            1,
        ),
        # Beyond the monthly horizon: pruned outright, never archived.
        (
            NOW,
            [
                (timedelta(days=retention_months() * 31 + 5), "ancient"),
                (timedelta(days=retention_months() * 31 + 40), "older"),
            ],
            2,
            0,
        ),
    ],
)
def test_run_retention_cleanup_applies_the_documented_policy(
    moments: datetime,
    spec: List[tuple],
    expected_deleted: int,
    expected_archived: int,
    service: StateVersionsService,
    adapter: FakeAdapter,
    minio: FakeMinio,
):
    _retention_case(adapter, moments, spec)
    for row in list(adapter.rows):
        minio.seed(row["object_key"])

    summary = await_wrap(service.run_retention_cleanup(now=moments))

    assert summary == {"deleted": expected_deleted, "archived": expected_archived, "errors": 0}
    assert len(adapter.rows) == len(spec) - expected_deleted
    for row in adapter.rows:
        if row["is_archive"]:
            assert row["retained_until"] is None  # an anchor never expires
        else:
            assert row["created_at"] > moments - timedelta(days=retention_days())


def test_run_retention_cleanup_does_not_double_anchor_a_month(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    """A month anchored by LAST NIGHT's run gains no second anchor tonight."""
    adapter.add_row(
        version_seq=1,
        created_at=NOW - timedelta(days=31),
        object_key="k/a",
        retained_until=NOW - timedelta(days=1),
        is_archive=True,
    )
    adapter.add_row(
        version_seq=2,
        created_at=NOW - timedelta(days=33),  # same calendar month, unanchored
        object_key="k/b",
        retained_until=NOW + timedelta(days=1),
    )

    summary = await_wrap(service.run_retention_cleanup(now=NOW))

    assert summary["archived"] == 0
    assert summary["deleted"] == 1


def test_run_retention_cleanup_leaves_undated_rows_alone(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio
):
    adapter.rows.append(
        {
            "id": "ghost",
            "project_id": PROJECT,
            "session_id": None,
            "version_seq": 99,
            "bucket": BUCKET,
            "object_key": "k/ghost",
            "sha256": "b" * 64,
            "size_bytes": 1,
            "triggered_by": TRIGGER_APPLY,
            "actor_uid": None,
            "is_archive": False,
            "retained_until": NOW - timedelta(days=1),
            "created_at": None,
        }
    )

    summary = await_wrap(service.run_retention_cleanup(now=NOW))

    assert summary == {"deleted": 0, "archived": 0, "errors": 0}
    assert [row["id"] for row in adapter.rows] == ["ghost"]


def test_run_retention_cleanup_prunes_the_row_even_when_the_object_stubbornly_refuses(
    service: StateVersionsService, adapter: FakeAdapter, minio: FakeMinio, monkeypatch: pytest.MonkeyPatch
):
    adapter.add_row(
        version_seq=1,
        created_at=NOW - timedelta(days=retention_months() * 31 + 1),
        object_key="k/stubborn",
        retained_until=NOW - timedelta(days=1),
    )

    def explode(*_: Any, **__: Any) -> None:
        raise RuntimeError("bucket unreachable")

    monkeypatch.setattr(minio, "remove_object", explode)

    summary = await_wrap(service.run_retention_cleanup(now=NOW))

    assert summary["deleted"] == 1  # the LEDGER drives pruning ...
    assert summary["errors"] == 1   # ... storage lag is disclosed, not hidden
    assert adapter.rows == []


def test_retention_knobs_read_the_environment_at_call_time(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(state_versions.RETENTION_DAILY_DAYS_ENV, raising=False)
    monkeypatch.delenv(state_versions.RETENTION_MONTHS_ENV, raising=False)
    assert retention_days() == state_versions.DEFAULT_RETENTION_DAYS
    assert retention_months() == state_versions.DEFAULT_RETENTION_MONTHS

    monkeypatch.setenv(state_versions.RETENTION_DAILY_DAYS_ENV, "7")
    monkeypatch.setenv(state_versions.RETENTION_MONTHS_ENV, "not-a-number")
    assert retention_days() == 7
    assert retention_months() == state_versions.DEFAULT_RETENTION_MONTHS


# ---------------------------------------------------------------------------
# 8. Router surface (auth overridden, service doubled - test_state_router_backends style)
# ---------------------------------------------------------------------------


class FakeVersionsService:
    """Recorder double standing in for ``state_versions.state_versions_service``."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.raise_value: Optional[BaseException] = None

    async def list_versions(self, project_id: str, *, include_expired: bool = False, limit: int = 100):
        self.calls.append({"verb": "list", "project_id": project_id, "limit": limit})
        if self.raise_value:
            raise self.raise_value
        return [
            {
                "id": "v1",
                "version_seq": 1,
                "created_at": "2026-03-31T10:00:00Z",
                "triggered_by": TRIGGER_APPLY,
                "actor_uid": None,
                "is_archive": False,
                "retained_until": "2026-04-30T10:00:00Z",
                "size_bytes": 12,
                "sha256": "a" * 64,
                "object_key": "k/v1",
                "present_in_storage": True,
            }
        ]

    async def capture_snapshot(self, **kwargs):
        self.calls.append({"verb": "capture", **kwargs})
        if self.raise_value:
            raise self.raise_value
        if kwargs.get("project_id") == "proj-none":
            return None
        return {"id": "v2", "version_seq": 3, "triggered_by": TRIGGER_MANUAL, "object_key": "k/v2"}

    async def restore_version(self, **kwargs):
        self.calls.append({"verb": "restore", **kwargs})
        if self.raise_value:
            raise self.raise_value
        return {
            "restored": True,
            "restored_version": {"id": kwargs["version_id"]},
            "backup_version": {"id": "backup-1"},
            "sha256": "a" * 64,
        }

    async def export_bundle(self, project_id: str, version_id: str):
        self.calls.append({"verb": "bundle", "project_id": project_id, "version_id": version_id})
        return iter([b"gz-bytes"]), "proj-42-v1-20260331.tfstate.tar.gz", {"version_seq": 1}

    def lock_status(self, project_id: str, **_: Any) -> Dict[str, Any]:
        self.calls.append({"verb": "locks", "project_id": project_id})
        return {
            "locked": True,
            "lock_key": "k.tfstate.tflock",
            "holder": {"who": "ana@host"},
            "raw": "{...}",
            "last_modified": None,
            "bucket": BUCKET,
            "project_id": project_id,
        }

    def force_unlock(self, project_id: str, *, admin_uid: str, reason: str) -> Dict[str, Any]:
        self.calls.append(
            {"verb": "unlock", "project_id": project_id, "admin_uid": admin_uid, "reason": reason}
        )
        return {"unlocked": True, "removed_key": "k.tfstate.tflock", "previous_holder": None}


@pytest.fixture
def versions(monkeypatch: pytest.MonkeyPatch) -> FakeVersionsService:
    double = FakeVersionsService()
    monkeypatch.setattr(state_versions, "state_versions_service", double, raising=False)
    return double


@pytest.fixture
def client(versions: FakeVersionsService, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    import config.roles as roles

    app = FastAPI()
    app.include_router(state_router.router)
    app.dependency_overrides[verify_access_token] = lambda: EDITOR

    async def allow(workspace_id: str, user: Dict[str, Any]) -> bool:
        return True

    monkeypatch.setattr(state_router, "check_edit_permissions", allow)
    monkeypatch.setattr(roles, "is_admin", lambda role: str(role).lower() == "admin")
    return TestClient(app, raise_server_exceptions=False)


def _principal(client: TestClient, user: Dict[str, Any]) -> None:
    client.app.dependency_overrides[verify_access_token] = lambda: user


def test_versions_list_answers_the_dashboard_envelope(client: TestClient, versions: FakeVersionsService):
    response = client.get(f"/api/state/{PROJECT}/versions")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["project_id"] == PROJECT
    assert body["count"] == 1
    assert body["versions"][0]["present_in_storage"] is True
    assert versions.calls == [{"verb": "list", "project_id": PROJECT, "limit": 100}]


def test_versions_list_validates_the_limit_window(client: TestClient):
    assert client.get(f"/api/state/{PROJECT}/versions", params={"limit": 0}).status_code == 422
    assert client.get(f"/api/state/{PROJECT}/versions", params={"limit": 5000}).status_code == 422


def test_manual_snapshot_requires_edit_rights_and_reports_a_missing_backend(
    client: TestClient, versions: FakeVersionsService
):
    response = client.post(f"/api/state/{PROJECT}/versions/snapshot", json={"session_id": "sess-1"})

    assert response.status_code == 200
    assert response.json()["version"]["version_seq"] == 3
    assert versions.calls[-1]["triggered_by"] == TRIGGER_MANUAL
    assert versions.calls[-1]["session_id"] == "sess-1"

    _principal(client, ADMIN)
    orphan = client.post("/api/state/proj-none/versions/snapshot", json={})
    assert orphan.status_code == 400
    assert orphan.json()["detail"]["error_class"] == "state_versions_no_backend"


def test_restore_maps_a_confirmation_mismatch_to_a_structured_400(
    client: TestClient, versions: FakeVersionsService
):
    versions.raise_value = ValueError(state_versions.ERROR_CONFIRMATION_MISMATCH)

    response = client.post(
        f"/api/state/{PROJECT}/versions/v1/restore",
        json={"confirm_project_name": "typo'd name"},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert set(detail) == {"error", "error_class"}
    assert detail["error_class"] == "state_restore_confirmation_mismatch"


def test_restore_maps_a_held_lock_to_a_conflict(client: TestClient, versions: FakeVersionsService):
    versions.raise_value = ValueError(state_versions.ERROR_LOCKED)

    response = client.post(
        f"/api/state/{PROJECT}/versions/v1/restore",
        json={"confirm_project_name": PROJECT_NAME},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["error_class"] == "state_locked_restore_refused"


def test_restore_demands_the_typed_confirmation_field(client: TestClient):
    response = client.post(f"/api/state/{PROJECT}/versions/v1/restore", json={})

    assert response.status_code == 422


def test_locks_are_visible_and_disclose_admin_capability(
    client: TestClient, versions: FakeVersionsService
):
    response = client.get(f"/api/state/{PROJECT}/locks")

    assert response.status_code == 200
    body = response.json()
    assert body["locked"] is True
    assert body["holder"]["who"] == "ana@host"
    assert body["force_unlock_available"] is False  # editor
    assert "raw" not in body  # the holder's hostname is not broadcast

    _principal(client, ADMIN)
    assert client.get(f"/api/state/{PROJECT}/locks").json()["force_unlock_available"] is True


def test_force_unlock_is_admin_only_and_audits_the_reason(
    client: TestClient, versions: FakeVersionsService, monkeypatch: pytest.MonkeyPatch
):
    events: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        state_router.audit_logger, "log_event", lambda event, details=None: events.append(
            {"event": event, "details": details or {}}
        )
    )

    denied = client.post(
        f"/api/state/{PROJECT}/locks/force-unlock", json={"reason": "wedged after a crash"}
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["error_class"] == "state_backend_admin_required"
    assert all(call["verb"] != "unlock" for call in versions.calls)

    _principal(client, ADMIN)
    granted = client.post(
        f"/api/state/{PROJECT}/locks/force-unlock", json={"reason": "wedged after a crash"}
    )
    assert granted.status_code == 200
    assert granted.json()["unlocked"] is True
    audited = [event for event in events if event["event"] == "state_lock_force_unlocked"]
    assert audited and audited[0]["details"]["reason"] == "wedged after a crash"
    assert audited[0]["details"]["actor"] == "uid-admin"


def test_force_unlock_demands_a_substantive_reason(client: TestClient):
    _principal(client, ADMIN)

    assert client.post(f"/api/state/{PROJECT}/locks/force-unlock", json={"reason": "short"}).status_code == 422
    assert client.post(f"/api/state/{PROJECT}/locks/force-unlock", json={}).status_code == 422


def test_bundle_streams_gzip_with_an_attachment_header(client: TestClient, versions: FakeVersionsService):
    response = client.get(f"/api/state/{PROJECT}/versions/v1/bundle")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/gzip"
    assert response.headers["content-disposition"] == (
        'attachment; filename="proj-42-v1-20260331.tfstate.tar.gz"'
    )
    assert response.content == b"gz-bytes"


def test_new_routes_do_not_collide_with_the_session_catch_all(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """ROUTE-ORDER GUARD: ``/{session_id}`` must not swallow ``/versions`` or ``/locks``."""

    def exploding_load(session_id: str) -> Any:
        raise AssertionError(f"catch-all route swallowed a version route ({session_id!r})")

    monkeypatch.setattr(state_router.state_repository, "load_state", exploding_load)

    assert client.get(f"/api/state/{PROJECT}/versions").status_code == 200
    assert client.get(f"/api/state/{PROJECT}/locks").status_code == 200


# ---------------------------------------------------------------------------
# Tiny helper: run a coroutine without dragging in pytest-asyncio
# ---------------------------------------------------------------------------


def await_wrap(coroutine: Any) -> Any:
    """Drive one coroutine to completion (repo has no pytest-asyncio plugin)."""
    import asyncio

    return asyncio.run(coroutine)
