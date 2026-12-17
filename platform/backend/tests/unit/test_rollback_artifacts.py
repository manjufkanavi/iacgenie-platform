# SPDX-License-Identifier: MPL-2.0
"""F7.9 rollback artifacts - pure-unit tests (no MinIO, no DB, no tofu binary).

Strategy cloned from ``tests/unit/test_state_backend.py`` and
``tests/unit/test_state_versions.py``: every sandbox is a TEMPORARY DIRECTORY,
the F2.1/F7.9 configuration knobs are monkeypatched environment + storage-config
attributes, and the two external systems are replaced by RECORDING DOUBLES. The
assertions are therefore about the POLICY this feature encodes - which storage
mode was chosen, what a first-ever apply records, that a lost state object is not
an outage, that a sequence race is retried once, and above all that a restore
REFUSES to claim success when the bytes it read back differ - and never about a
real bucket, a real PostgreSQL or a real OpenTofu run.

Seams swapped (all module attributes, never the code under test):

  * ``services.rollback_artifacts._minio_client`` -> :class:`FakeMinio`
    (dict-backed objects, an optional post-write corruption hook and a
    ``fail_with`` lever for transport faults);
  * ``services.rollback_artifacts._current_adapter`` -> ``None`` by default, so a
    developer's ``app_factory`` can never leak into these tests; tests that need
    a database pass a :class:`FakeAdapter` explicitly;
  * ``STATE_BACKEND_ENABLED`` / ``STATE_BACKEND_KEY_PREFIX`` / the MinIO
    coordinates on the ``config.storage_config.storage_config`` singleton (built
    ONCE at import, hence patched on the instance - the same discipline
    ``test_state_backend._enable_remote_state`` documents).

Absence detection is tested through a DEPENDENCY-FREE error stand-in: the service
classifies a failed GET by duck-typing a lowercase ``code`` attribute, so
:class:`FakeS3Error` reproduces ``minio.error.S3Error`` faithfully enough without
the SDK being installed at all.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_rollback_artifacts.py -q
"""

import io
import json
import sys
import tarfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import rollback_artifacts as artifacts  # noqa: E402
from services import state_backend  # noqa: E402
from services.rollback_artifacts import (  # noqa: E402
    MAX_CODE_FILES,
    MEMBER_CODE,
    MEMBER_MANIFEST,
    MEMBER_PLAN,
    MEMBER_STATE,
    PURPOSE_PRE_APPLY,
    PURPOSE_PRE_RESTORE,
    STORAGE_FS,
    STORAGE_MINIO,
    CaptureError,
    RestoreError,
)
from _row_shape_fakes import _Row  # noqa: E402 (tests/unit is on sys.path under pytest)

SESSION = "sess-abc123"
PROJECT = "proj-42"
USER = "u1"
PREFIX = "iacgenie"
BUCKET = "state"
REGION = "eu-central-1"
ACCESS_KEY = "minio-access-key"
SECRET_KEY = "***"
LIVE_KEY = f"{PREFIX}/{PROJECT}/{SESSION}.tfstate"
STATE_BYTES = b'{\n  "serial": 1,\n  "resources": []\n}\n'
PLAN_DESCRIPTOR = {"sha256": "ab" * 32, "parsed": {"format": "terraform", "resource_changes": []}}

CREATED_AT = datetime(2026, 3, 3, 10, 10, 10)


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeS3Error(Exception):
    """Stand-in for ``minio.error.S3Error`` carrying only the attribute that matters.

    The service decides "object absent" versus "storage hurt me" by reading a
    LOWERCASE ``code`` attribute (``_looks_absent``), so this stand-in is faithful
    without dragging the SDK into the test process - which is exactly why the
    classification is duck-typed in the first place.
    """

    def __init__(self, code: str, message: str = "object absent") -> None:
        super().__init__(message)
        self.code = code


class FakeResponse:
    """Minimal ``urllib3`` alike: read() the payload, close() politely."""

    def __init__(self, payload: bytes) -> None:
        self._buffer = io.BytesIO(payload)

    def read(self) -> bytes:
        return self._buffer.read()

    def close(self) -> None:
        self._buffer.close()


class FakeMinio:
    """In-memory S3: objects, a journal of both verbs, and two sabotage levers."""

    def __init__(self) -> None:
        self.objects: Dict[Tuple[str, str], bytes] = {}
        self.gets: List[Tuple[str, str]] = []
        self.puts: List[Dict[str, Any]] = []
        #: Set by a test to make the NEXT operation blow up (transport fault).
        self.fail_with: Optional[BaseException] = None
        #: Callable ``(key, payload) -> payload`` applied to every write, letting a
        #: test flip stored bytes so restore verification fails on demand.
        self.corrupt_after_put: Optional[Callable[[str, bytes], bytes]] = None

    # -- reads ---------------------------------------------------------------
    def get_object(self, bucket: str, key: str) -> FakeResponse:
        if self.fail_with is not None:
            raise self.fail_with
        self.gets.append((bucket, key))
        if (bucket, key) not in self.objects:
            raise FakeS3Error("NoSuchKey", f"{bucket}/{key}")
        return FakeResponse(self.objects[(bucket, key)])

    # -- writes --------------------------------------------------------------
    def put_object(
        self,
        bucket: str,
        key: str,
        data: Any,
        length: Optional[int] = None,
        content_type: Optional[str] = None,
        **_: Any,
    ) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        payload = data.read() if hasattr(data, "read") else bytes(data)
        if self.corrupt_after_put is not None:
            payload = self.corrupt_after_put(key, payload)
        self.objects[(bucket, key)] = payload
        self.puts.append(
            {"bucket": bucket, "key": key, "length": length, "content_type": content_type}
        )

    # -- test helpers --------------------------------------------------------
    def seed(self, bucket: str, key: str, payload: bytes) -> None:
        self.objects[(bucket, key)] = payload

    def under(self, prefix: str) -> List[str]:
        """Sorted object keys living under ``prefix`` (basenames only)."""
        return sorted(key[len(prefix) :] for (bucket, key) in self.objects if key.startswith(prefix))


class FakeAdapter:
    """Scripted stand-in for the SQL adapter.

    ``results`` is the SCRIPT: a FIFO queue whose entries are return values,
    EXCEPTION INSTANCES (raised instead of returned) or callables taking the params
    and answering either. Position therefore MATTERS - which is what lets a test
    script "this statement loses a race, that one succeeds". ``raises`` is a
    shortcut installing a fault on successive calls irrespective of the script.
    Every statement - SQL text, params and whether it was issued as a write - is
    journalled in ``calls`` so tests can assert on the statements themselves, not
    merely on their consequences.
    """

    def __init__(
        self,
        results: Optional[List[Any]] = None,
        raises: Optional[List[Any]] = None,
    ) -> None:
        self.script: List[Any] = list(results or [])
        self.faults: List[Any] = list(raises or [])
        self.calls: List[Dict[str, Any]] = []

    def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self._dispatch(sql, params or {}, write=False)

    def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self._dispatch(sql, params or {}, write=True)

    # -- internals -----------------------------------------------------------
    def _dispatch(self, sql: str, params: Dict[str, Any], *, write: bool) -> Any:
        flat = " ".join(sql.split())
        self.calls.append({"sql": flat, "params": dict(params), "write": bool(write)})
        if self.faults:
            fault = self.faults.pop(0)
            if callable(fault) and not isinstance(fault, type):
                fault = fault(dict(params))
            if isinstance(fault, BaseException):
                raise fault
        if not self.script:
            raise RuntimeError(f"FakeAdapter script exhausted by: {flat[:120]}")
        entry = self.script.pop(0)
        if isinstance(entry, BaseException):
            raise entry
        if callable(entry) and not isinstance(entry, type):
            entry = entry(dict(params))
        return entry

    def writes(self) -> List[Dict[str, Any]]:
        return [call for call in self.calls if call["write"]]

    def reads(self) -> List[Dict[str, Any]]:
        return [call for call in self.calls if not call["write"]]


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _set_storage(monkeypatch: pytest.MonkeyPatch, **attrs: Any) -> Any:
    """Patch the storage-config singleton (it is built once, at import time)."""
    config = state_backend._storage()
    for name, value in attrs.items():
        monkeypatch.setattr(type(config), name, value, raising=False)
        monkeypatch.setattr(config, name, value, raising=False)
    return config


def _remote_state_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """F2.1 off and credentials blanked - the honest "stay local" posture."""
    monkeypatch.setenv(state_backend.ENABLED_ENV, "false")
    _set_storage(
        monkeypatch,
        MINIO_STATE_BUCKET=BUCKET,
        MINIO_REGION=REGION,
        MINIO_ACCESS_KEY="",
        MINIO_SECRET_KEY="",
    )


def _remote_state_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """F2.1 on with usable credentials - MinIO becomes a legitimate home."""
    monkeypatch.setenv(state_backend.ENABLED_ENV, "true")
    monkeypatch.setenv(state_backend.ENDPOINT_ENV, "http://minio:9000")
    _set_storage(
        monkeypatch,
        MINIO_STATE_BUCKET=BUCKET,
        MINIO_REGION=REGION,
        MINIO_ACCESS_KEY=ACCESS_KEY,
        MINIO_SECRET_KEY=SECRET_KEY,
    )


def _write_marker(workspace: Path, *, enabled: bool = True, bucket: str = BUCKET, key: str = LIVE_KEY) -> None:
    """Drop the F2.1 marker a wired sandbox carries (it names the LIVE target)."""
    (workspace / state_backend.MARKER_FILENAME).write_text(
        json.dumps({"enabled": enabled, "bucket": bucket, "key": key, "project_id": PROJECT}),
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def _no_process_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests never borrow a developer's database (or pay to import one)."""
    monkeypatch.setattr(artifacts, "_current_adapter", lambda: None)


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tuple[str, Path]:
    """One realistic sandbox: IaC, nested modules, a dotted dir and no state.

    Returns ``(workspace_root, workspace_path)``. Remote state starts OFF so each
    test opts in explicitly instead of inheriting a global toggle.
    """
    root = tmp_path / "sandboxes"
    root.mkdir(parents=True, exist_ok=True)
    workspace = root / SESSION
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / ".iacgenie-tofu.json").write_text(
        json.dumps({"project_id": PROJECT, "user_id": USER}), encoding="utf-8"
    )
    (workspace / "main.tf").write_text('resource "null_resource" "primary" {}\n', encoding="utf-8")
    (workspace / "variables.tfvars").write_text('region = "eu-central-1"\n', encoding="utf-8")
    nested = workspace / "nested"
    nested.mkdir(exist_ok=True)
    (nested / "mod.tf").write_text('# nested module\n', encoding="utf-8")
    hidden = workspace / ".hidden"
    hidden.mkdir(exist_ok=True)
    (hidden / "skip.tf").write_text("# generated scaffolding - never archived\n", encoding="utf-8")

    monkeypatch.setenv("WORKSPACE_ROOT", str(root))
    # Pin the object-prefix namespace so locator assertions are absolute.
    monkeypatch.setenv(state_backend.KEY_PREFIX_ENV, PREFIX)
    _remote_state_off(monkeypatch)
    return str(root), workspace


def _unpack(payload: bytes) -> Dict[str, bytes]:
    """Archive bytes -> ``{member name: payload}`` (order-independent comparisons)."""
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        out: Dict[str, bytes] = {}
        for member in archive.getmembers():
            handle = archive.extractfile(member)
            out[str(member.name)] = handle.read() if handle is not None else b""
        return out


def _build_tar(entries: Dict[str, bytes]) -> bytes:
    """Hand-build a tar.gz (used to feed restore_code ARBITRARY, hostile names)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, payload in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _ledger_row(descriptor: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
    """A ledger-shaped row for the restore helpers (capture returns a descriptor)."""
    row: Dict[str, Any] = {
        "id": descriptor["artifact_id"],
        "project_id": descriptor["project_id"],
        "session_id": descriptor["session_id"],
        "artifact_seq": descriptor["artifact_seq"],
        "purpose": descriptor["purpose"],
        "storage": descriptor["storage"],
        "locator": descriptor["locator"],
        "state_bucket": BUCKET if descriptor["storage"] == STORAGE_MINIO else None,
        "state_sha256": descriptor["state"]["sha256"],
        "state_size_bytes": descriptor["state"]["size_bytes"],
        "state_present": descriptor["state"]["present"],
        "code_sha256": descriptor["code"]["sha256"],
        "code_size_bytes": descriptor["code"]["size_bytes"],
        "code_file_count": descriptor["code"]["file_count"],
        "plan_sha256": descriptor["plan"]["sha256"],
        "plan_size_bytes": descriptor["plan"]["size_bytes"],
        "rolled_back_at": None,
        "rolled_back_by": None,
        "restored_from_id": None,
        "retained_until": None,
        "created_at": CREATED_AT,
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# Capture - filesystem mode
# ---------------------------------------------------------------------------


async def test_capture_fs_mode_writes_triad_and_row(ws: Tuple[str, Path]) -> None:
    """Backend off => the triad lands under ``_rollbacks/`` and the row says so."""
    root, _workspace = ws
    adapter = FakeAdapter(results=[{"next_seq": 7}, None])

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION,
        workspace_root=root,
        purpose=PURPOSE_PRE_APPLY,
        actor_uid=USER,
        plan_descriptor=dict(PLAN_DESCRIPTOR),
        adapter=adapter,
    )

    assert descriptor["storage"] == STORAGE_FS
    assert descriptor["project_id"] == PROJECT
    assert descriptor["artifact_seq"] == 7
    assert descriptor["locator"].startswith(f"_rollbacks/{PROJECT}/")

    folder = Path(root) / descriptor["locator"]
    assert folder.is_dir()
    assert sorted(path.name for path in folder.iterdir()) == [MEMBER_CODE, MEMBER_MANIFEST, MEMBER_PLAN]
    # No state anywhere in this sandbox, so no state member may be invented.
    assert not (folder / MEMBER_STATE).exists()

    archived_code = _unpack((folder / MEMBER_CODE).read_bytes())
    assert sorted(archived_code) == ["main.tf", "nested/mod.tf", "variables.tfvars"]

    manifest = json.loads((folder / MEMBER_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["artifact_id"] == descriptor["artifact_id"]
    assert manifest["purpose"] == PURPOSE_PRE_APPLY
    assert manifest["storage"] == STORAGE_FS
    assert manifest["state_present"] is False
    assert manifest["plan_present"] is True
    assert manifest["members"][MEMBER_CODE]["sha256"] == descriptor["code"]["sha256"]
    assert manifest["members"][MEMBER_PLAN]["sha256"] == descriptor["plan"]["sha256"]
    assert manifest["code"]["files"] == ["main.tf", "nested/mod.tf", "variables.tfvars"]

    # The parsed plan is re-serialised canonically, so the digest is reproducible.
    canonical = json.dumps(PLAN_DESCRIPTOR["parsed"], indent=2, sort_keys=True).encode("utf-8")
    assert descriptor["plan"]["sha256"] == artifacts._sha256(canonical)
    assert (folder / MEMBER_PLAN).read_bytes() == canonical

    writes = adapter.writes()
    assert len(writes) == 1, "exactly one ledger INSERT per capture"
    params = writes[0]["params"]
    assert params["purpose"] == PURPOSE_PRE_APPLY
    assert params["storage"] == STORAGE_FS
    assert params["locator"] == descriptor["locator"]
    assert params["artifact_seq"] == 7
    assert params["actor_uid"] == USER
    assert params["retained_until"] is None

    reads = adapter.reads()
    assert "COALESCE(MAX(artifact_seq)" in reads[0]["sql"]
    assert reads[0]["params"] == {"project_id": PROJECT}


async def test_capture_first_apply_has_no_state(ws: Tuple[str, Path]) -> None:
    """First-ever apply: state is ABSENT, not broken - and the row still exists."""
    root, workspace = ws
    adapter = FakeAdapter(results=[{"next_seq": 1}, None])

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION,
        workspace_root=root,
        plan_descriptor={},
        adapter=adapter,
    )

    assert descriptor["state"] == {"present": False, "sha256": None, "size_bytes": None}
    assert descriptor["plan"]["present"] is False
    params = adapter.writes()[0]["params"]
    assert params["state_present"] is False
    assert params["state_sha256"] is None
    assert params["state_size_bytes"] is None
    assert params["code_sha256"] == descriptor["code"]["sha256"]
    assert not (Path(root) / descriptor["locator"] / MEMBER_STATE).exists()
    # Sandboxes are never mutated by a capture.
    assert sorted(path.name for path in workspace.iterdir()) == sorted(
        [".iacgenie-tofu.json", ".hidden", "main.tf", "nested", "variables.tfvars"]
    )


async def test_capture_local_state_when_file_present(ws: Tuple[str, Path]) -> None:
    """Local state on disk is archived byte-for-byte and hashed into the row."""
    root, workspace = ws
    (workspace / MEMBER_STATE).write_bytes(STATE_BYTES)
    adapter = FakeAdapter(results=[{"next_seq": 2}, None])

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=adapter
    )

    assert descriptor["state"]["present"] is True
    assert descriptor["state"]["sha256"] == artifacts._sha256(STATE_BYTES)
    assert descriptor["state"]["size_bytes"] == len(STATE_BYTES)
    archived = Path(root) / descriptor["locator"] / MEMBER_STATE
    assert archived.read_bytes() == STATE_BYTES
    params = adapter.writes()[0]["params"]
    assert params["state_present"] is True
    assert params["state_sha256"] == artifacts._sha256(STATE_BYTES)
    # ``fs`` rows carry no bucket: a relative locator is the whole address.
    assert params["state_bucket"] is None


async def test_capture_binds_approval_and_pre_restore_lineage(ws: Tuple[str, Path]) -> None:
    """Bindings travel with the triad; an unknown purpose is refused up front."""
    root, _workspace = ws
    adapter = FakeAdapter(results=[{"next_seq": 3}, None])

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION,
        workspace_root=root,
        purpose=PURPOSE_PRE_RESTORE,
        actor_uid=USER,
        apply_run_id="run-9",
        approved_plan_sha256="cd" * 32,
        restored_from_id="art-origin",
        adapter=adapter,
    )

    assert descriptor["purpose"] == PURPOSE_PRE_RESTORE
    params = adapter.writes()[0]["params"]
    assert params["apply_run_id"] == "run-9"
    assert params["approved_plan_sha256"] == "cd" * 32
    assert params["restored_from_id"] == "art-origin"

    with pytest.raises(CaptureError) as boom:
        await artifacts.capture_snapshot(
            session_id=SESSION, workspace_root=root, purpose="afternoon-snack", adapter=adapter
        )
    assert "purpose" in str(boom.value)


# ---------------------------------------------------------------------------
# Capture - MinIO mode
# ---------------------------------------------------------------------------


async def test_capture_minio_mode_uses_marker_and_uploads_under_rollbacks_prefix(
    ws: Tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backend on + creds => the triad joins the state bucket under ``_rollbacks/``."""
    root, workspace = ws
    _remote_state_on(monkeypatch)
    _write_marker(workspace)
    fake = FakeMinio()
    fake.seed(BUCKET, LIVE_KEY, STATE_BYTES)
    monkeypatch.setattr(artifacts, "_minio_client", lambda: fake)
    adapter = FakeAdapter(results=[{"next_seq": 4}, None])

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION,
        workspace_root=root,
        plan_descriptor=dict(PLAN_DESCRIPTOR),
        adapter=adapter,
    )

    assert descriptor["storage"] == STORAGE_MINIO
    assert descriptor["locator"].startswith(f"{PREFIX}/_rollbacks/{PROJECT}/")
    assert descriptor["state"]["sha256"] == artifacts._sha256(STATE_BYTES)

    prefix = f"{descriptor['locator']}/"
    assert fake.under(prefix) == [MEMBER_CODE, MEMBER_MANIFEST, MEMBER_PLAN, MEMBER_STATE]
    assert fake.objects[(BUCKET, prefix + MEMBER_STATE)] == STATE_BYTES
    assert fake.objects[(BUCKET, prefix + MEMBER_CODE)].startswith(b"\x1f\x8b")  # gzip magic

    # The live state object is READ, never overwritten by a capture.
    assert fake.objects[(BUCKET, LIVE_KEY)] == STATE_BYTES
    params = adapter.writes()[0]["params"]
    assert params["storage"] == STORAGE_MINIO
    assert params["state_bucket"] == BUCKET
    assert params["locator"] == descriptor["locator"]


async def test_capture_missing_state_object_is_not_a_fault(
    ws: Tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A brand-new stack has no state OBJECT yet: capture succeeds without it."""
    root, workspace = ws
    _remote_state_on(monkeypatch)
    _write_marker(workspace)
    fake = FakeMinio()  # intentionally empty - every GET answers NoSuchKey
    monkeypatch.setattr(artifacts, "_minio_client", lambda: fake)
    adapter = FakeAdapter(results=[{"next_seq": 1}, None])

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=adapter
    )

    assert descriptor["state"]["present"] is False
    assert descriptor["code"]["file_count"] == 3
    assert adapter.writes()[0]["params"]["state_present"] is False


async def test_capture_transport_fault_raises(
    ws: Tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outage is NOT "no state": the capture fails loudly for the router to weigh."""
    root, workspace = ws
    _remote_state_on(monkeypatch)
    _write_marker(workspace)
    fake = FakeMinio()
    fake.fail_with = RuntimeError("boom")
    monkeypatch.setattr(artifacts, "_minio_client", lambda: fake)

    with pytest.raises(CaptureError) as boom:
        await artifacts.capture_snapshot(
            session_id=SESSION, workspace_root=root, adapter=FakeAdapter(results=[{"next_seq": 1}])
        )
    assert "boom" in str(boom.value)


async def test_seq_collision_retries_once(ws: Tuple[str, Path]) -> None:
    """Two writers racing on MAX+1 lose once; the loser recomputes and retries."""
    root, _workspace = ws
    adapter = FakeAdapter(
        results=[
            {"next_seq": 4},
            Exception('duplicate key value violates unique constraint "uq_rollback_artifacts_seq"'),
            {"next_seq": 5},
            None,
        ]
    )

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=adapter
    )

    assert descriptor["artifact_seq"] == 5
    inserts = [call for call in adapter.writes() if "INSERT INTO rollback_artifacts" in call["sql"]]
    assert len(inserts) == 2, "the retry must be attempted exactly once more"
    assert inserts[0]["params"]["artifact_seq"] == 4
    assert inserts[1]["params"]["artifact_seq"] == 5
    assert len(adapter.reads()) == 2, "the sequence is reallocated, not guessed"


async def test_no_adapter_raises_capture_error(ws: Tuple[str, Path]) -> None:
    """Without a ledger there is no rollback point, so the capture must not pretend."""
    root, _workspace = ws

    with pytest.raises(CaptureError) as boom:
        await artifacts.capture_snapshot(session_id=SESSION, workspace_root=root, adapter=None)
    assert "database" in str(boom.value)


async def test_unmigrated_ledger_names_the_remedying_migration(ws: Tuple[str, Path]) -> None:
    """A missing table is an OPERATIONAL gap, so the message must name the cure."""
    root, _workspace = ws
    adapter = FakeAdapter(
        results=[{"next_seq": 1}],
        raises=[RuntimeError('relation "rollback_artifacts" does not exist')],
    )

    with pytest.raises(CaptureError) as boom:
        await artifacts.capture_snapshot(session_id=SESSION, workspace_root=root, adapter=adapter)
    assert "031" in str(boom.value), "the router turns this into an honest 503 - name the remedy"
    assert "migration 031" in str(boom.value)


# ---------------------------------------------------------------------------
# Ledger reads
# ---------------------------------------------------------------------------


def _tuple_row(**overrides: Any) -> Tuple[Any, ...]:
    """Positional row in ``_COLUMNS`` order - the shape psycopg really returns."""
    values: Dict[str, Any] = {
        "id": "art-1",
        "project_id": PROJECT,
        "session_id": SESSION,
        "artifact_seq": 3,
        "purpose": PURPOSE_PRE_APPLY,
        "storage": STORAGE_FS,
        "locator": f"_rollbacks/{PROJECT}/20260303-101010-deadbeef",
        "state_bucket": None,
        "state_sha256": "cd" * 32,
        "state_size_bytes": 42,
        "state_present": True,
        "code_sha256": "ee" * 32,
        "code_size_bytes": 2048,
        "code_file_count": 3,
        "plan_sha256": None,
        "plan_size_bytes": None,
        "approved_plan_sha256": "ab" * 32,
        "apply_run_id": "run-9",
        "actor_uid": USER,
        "rolled_back_at": CREATED_AT,
        "rolled_back_by": "u2",
        "restored_from_id": None,
        "retained_until": None,
        "created_at": CREATED_AT,
    }
    values.update(overrides)
    return tuple(values[column] for column in artifacts._COLUMNS)


async def test_list_and_get_normalize_rows() -> None:
    """Tuple rows become JSON-ready dicts; a process without a DB lists nothing."""
    adapter = FakeAdapter(results=[[_tuple_row()], [_tuple_row(id="art-2")]])

    listed = await artifacts.list_artifacts(session_id=SESSION, project_id=PROJECT, adapter=adapter)
    assert len(listed) == 1
    row = listed[0]
    assert row["id"] == "art-1"
    assert row["artifact_seq"] == 3
    assert row["state_present"] is True
    assert row["rolled_back_by"] == "u2"
    assert row["created_at"] == CREATED_AT.isoformat()
    assert row["rolled_back_at"] == CREATED_AT.isoformat()
    assert row["retained_until"] is None

    where = adapter.reads()[0]
    # _run_sql rewrites DBAPI pyformat placeholders to SQLAlchemy named binds
    # (text() ignores %(...)s), so the adapter receives :name style here.
    assert "session_id = :session_id" in where["sql"]
    assert "project_id = :project_id" in where["sql"]
    assert where["params"] == {"session_id": SESSION, "project_id": PROJECT, "limit": 50}

    single = await artifacts.get_artifact("art-2", adapter=adapter)
    assert single is not None and single["id"] == "art-2"
    assert adapter.reads()[-1]["sql"].endswith("WHERE id = :id")

    # Reads degrade: no adapter is an empty list, never an exception.
    assert await artifacts.list_artifacts(session_id=SESSION) == []
    assert await artifacts.get_artifact("art-1") is None


# ---------------------------------------------------------------------------
# Row-shape normalization (kanban T17) - ``_rows_of`` must honour a Row's own
# column names instead of assuming every projection is the 24-column ledger.
# ---------------------------------------------------------------------------


async def test_sequence_row_keeps_its_real_column_name(ws: Tuple[str, Path]) -> None:
    """A single-column aggregate Row keys its value by NAME, not by position.

    ``_SEQ_SQL`` selects ONE column, so the old positional zip filed ``next_seq``
    under ``'id'`` and every re-apply silently fell back to seq 1 - colliding on
    ``uq_rollback_artifacts_seq`` the moment a first triad existed (T17).
    """
    root, _workspace = ws
    adapter = FakeAdapter(results=[_Row({"next_seq": 2}), None])

    await artifacts.capture_snapshot(session_id=SESSION, workspace_root=root, adapter=adapter)

    assert adapter.writes()[0]["params"]["artifact_seq"] == 2, (
        "a pre_apply re-capture must take seq 2, never fall back to 1"
    )

    direct = FakeAdapter(results=[_Row({"next_seq": 2})])
    assert await artifacts._next_sequence(direct, PROJECT) == 2


async def test_full_ledger_row_maps_every_field() -> None:
    """A 24-column Row carries the ledger shape in ``_mapping`` - same view as the tuple path."""
    values = dict(zip(artifacts._COLUMNS, _tuple_row()))
    adapter = FakeAdapter(results=[[_Row(values)], [_Row({**values, "id": "art-2"})]])

    listed = await artifacts.list_artifacts(session_id=SESSION, project_id=PROJECT, adapter=adapter)
    assert len(listed) == 1
    row = listed[0]
    assert row["id"] == "art-1"
    assert row["artifact_seq"] == 3
    assert row["state_present"] is True
    assert row["rolled_back_by"] == "u2"
    assert row["created_at"] == CREATED_AT.isoformat()

    single = await artifacts.get_artifact("art-2", adapter=adapter)
    assert single is not None and single["id"] == "art-2"


def test_positional_tuple_rows_still_zip_against_the_ledger_shape() -> None:
    """True positional drivers keep the old contract: order IS the key source."""
    row = artifacts._rows_of([_tuple_row()])[0]
    assert row["id"] == "art-1"
    assert row["artifact_seq"] == 3


def test_describe_row_coerces_a_mapping_sourced_ledger_row() -> None:
    """Coercion survives both shapes: datetime -> ISO, bool -> bool, ints -> ints."""
    values = dict(zip(artifacts._COLUMNS, _tuple_row()))

    described = artifacts._describe_row(artifacts._rows_of([_Row(values)])[0])

    assert described["created_at"] == CREATED_AT.isoformat()
    assert described["rolled_back_at"] == CREATED_AT.isoformat()
    assert described["state_present"] is True
    assert described["artifact_seq"] == 3
    assert described["code_size_bytes"] == 2048
    assert described["retained_until"] is None


async def test_mark_rolled_back_issues_guarded_update() -> None:
    """Only the FIRST restoration is stamped; a repeat click changes nothing."""
    adapter = FakeAdapter(results=[SimpleNamespace(rowcount=1)])

    assert await artifacts.mark_rolled_back("art-1", actor_uid=USER, adapter=adapter) is True
    call = adapter.writes()[0]
    assert "rolled_back_at IS NULL" in call["sql"]
    assert call["params"]["id"] == "art-1"
    assert call["params"]["actor"] == USER
    assert isinstance(call["params"]["now"], datetime)

    # Zero affected rows = somebody already consumed this triad.
    quiet = FakeAdapter(results=[SimpleNamespace(rowcount=0)])
    assert await artifacts.mark_rolled_back("art-1", actor_uid=USER, adapter=quiet) is False

    # Drivers that hide the rowcount leave no proof either way: answer True rather
    # than punishing a completed restore (documented ambiguity).
    blind = FakeAdapter(results=["OK"])
    assert await artifacts.mark_rolled_back("art-1", actor_uid=USER, adapter=blind) is True


async def test_read_member_rejects_anything_but_the_four_fixed_names(
    ws: Tuple[str, Path]
) -> None:
    """Addressing is by FIXED member name - a traversal oracle would be a hole."""
    root, _workspace = ws
    row = {"storage": STORAGE_FS, "locator": f"_rollbacks/{PROJECT}/fold", "session_id": SESSION}

    with pytest.raises(ValueError):
        await artifacts.read_member(row, "../../etc/passwd", workspace_root=root)
    with pytest.raises(ValueError):
        await artifacts.read_member({"storage": "tape", "locator": "x"}, MEMBER_CODE, workspace_root=root)


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


async def test_restore_state_minio_round_trip_verifies_sha(
    ws: Tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drift the live object, restore the artifact, prove the bytes came back."""
    root, workspace = ws
    _remote_state_on(monkeypatch)
    _write_marker(workspace)
    fake = FakeMinio()
    fake.seed(BUCKET, LIVE_KEY, STATE_BYTES)
    monkeypatch.setattr(artifacts, "_minio_client", lambda: fake)

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=FakeAdapter(results=[{"next_seq": 1}, None])
    )
    # Somebody applies something reckless in the meantime.
    fake.seed(BUCKET, LIVE_KEY, b'{"serial": 99, "tampered": true}')

    result = await artifacts.restore_state(
        _ledger_row(descriptor), workspace_root=root
    )

    assert result["target"] == STORAGE_MINIO
    assert result["bucket"] == BUCKET
    assert result["key"] == LIVE_KEY
    assert result["sha256_verified"] is True
    assert result["size_bytes"] == len(STATE_BYTES)
    assert fake.objects[(BUCKET, LIVE_KEY)] == STATE_BYTES
    assert fake.puts[-1]["key"] == LIVE_KEY


async def test_restore_state_detects_corruption(
    ws: Tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that does not stick must be reported as FAILURE, not as a rollback."""
    root, workspace = ws
    _remote_state_on(monkeypatch)
    _write_marker(workspace)
    fake = FakeMinio()
    fake.seed(BUCKET, LIVE_KEY, STATE_BYTES)
    monkeypatch.setattr(artifacts, "_minio_client", lambda: fake)

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=FakeAdapter(results=[{"next_seq": 1}, None])
    )
    # Sabotage the LIVE write only - the archived triad stays pristine.
    fake.corrupt_after_put = lambda key, payload: payload[::-1] if key == LIVE_KEY else payload

    with pytest.raises(RestoreError) as boom:
        await artifacts.restore_state(_ledger_row(descriptor), workspace_root=root)
    assert "mismatch" in str(boom.value)


async def test_restore_state_without_state_or_bytes_raises(ws: Tuple[str, Path]) -> None:
    """Restoring a triad that carries no state is a mistake, not a no-op success."""
    root, _workspace = ws
    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=FakeAdapter(results=[{"next_seq": 1}, None])
    )

    with pytest.raises(RestoreError):
        await artifacts.restore_state(_ledger_row(descriptor), workspace_root=root)

    vanished = _ledger_row(descriptor, state_present=True, state_sha256="ff" * 32)
    with pytest.raises(RestoreError) as boom:
        await artifacts.restore_state(vanished, workspace_root=root)
    assert "no state bytes" in str(boom.value)


async def test_restore_state_local_fallback(ws: Tuple[str, Path]) -> None:
    """Backend off => the live target is the sandbox file, verified the same way."""
    root, workspace = ws
    (workspace / MEMBER_STATE).write_bytes(STATE_BYTES)
    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=FakeAdapter(results=[{"next_seq": 1}, None])
    )
    (workspace / MEMBER_STATE).unlink()
    assert not (workspace / MEMBER_STATE).exists()

    result = await artifacts.restore_state(_ledger_row(descriptor), workspace_root=root)

    assert result["target"] == "local"
    assert result["path"] == str(workspace / MEMBER_STATE)
    assert result["sha256_verified"] is True
    assert (workspace / MEMBER_STATE).read_bytes() == STATE_BYTES


async def test_restore_code_wipes_then_extracts_safely(ws: Tuple[str, Path]) -> None:
    """Hostile archive members are refused; stale IaC disappears before extraction."""
    root, workspace = ws
    folder = Path(root) / f"_rollbacks/{PROJECT}/20260303-101010-cafe1234"
    folder.mkdir(parents=True)
    hostile = {
        "../evil.tf": b'resource "null_resource" "escape" {}\n',
        "/abs.tf": b'resource "null_resource" "absolute" {}\n',
        ".dot/x.tf": b"# planted in a dot-directory\n",
        "notes.txt": b"not IaC at all\n",
        "good.tf": b'resource "null_resource" "wanted" {}\n',
        "sub/ok.tfvars": b'wanted = true\n',
    }
    (folder / MEMBER_CODE).write_bytes(_build_tar(hostile))
    (workspace / "stale.tf").write_text("# left behind by the bad apply\n", encoding="utf-8")

    row = {
        "id": "art-code",
        "project_id": PROJECT,
        "session_id": SESSION,
        "storage": STORAGE_FS,
        "locator": f"_rollbacks/{PROJECT}/20260303-101010-cafe1234",
    }
    result = await artifacts.restore_code(row, workspace_root=root)

    assert result["restored"] == ["good.tf", "sub/ok.tfvars"]
    assert "../evil.tf" in result["skipped"]
    assert "/abs.tf" in result["skipped"]
    assert ".dot/x.tf" in result["skipped"]
    assert "notes.txt" in result["skipped"]
    # The wipe phase is what makes this a rollback rather than an overlay.
    assert not (workspace / "stale.tf").exists()
    assert not (workspace / "main.tf").exists()
    assert result["wiped"] >= 2
    assert (workspace / "good.tf").read_bytes() == hostile["good.tf"]
    assert (workspace / "sub" / "ok.tfvars").read_bytes() == hostile["sub/ok.tfvars"]
    assert not (workspace.parent / "evil.tf").exists()
    assert not (workspace / ".dot").exists()


async def test_generated_backend_block_survives_a_code_rollback(ws: Tuple[str, Path]) -> None:
    """F2.1 wiring is INFRASTRUCTURE: never archived, never wiped, never overwritten.

    Without the exemption a code rollback would delete the sandbox's ``backend
    "s3"`` block (or stomp it with a stale copy), silently demoting a
    remote-state project to LOCAL state halfway through an incident.
    """
    root, workspace = ws
    generated = workspace / state_backend.GEN_BACKEND_FILENAME
    generated.write_text('terraform {\n  backend "s3" {}\n}\n', encoding="utf-8")

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=FakeAdapter(results=[{"next_seq": 1}, None])
    )
    archived = _unpack((Path(root) / descriptor["locator"] / MEMBER_CODE).read_bytes())
    assert state_backend.GEN_BACKEND_FILENAME not in archived
    assert descriptor["code"]["file_count"] == 3, "the three AUTHORED files are still captured"

    locator = f"_rollbacks/{PROJECT}/20260303-111111-beef0000"
    folder = Path(root) / locator
    folder.mkdir(parents=True)
    (folder / MEMBER_CODE).write_bytes(
        _build_tar(
            {
                state_backend.GEN_BACKEND_FILENAME: b'terraform {\n  backend "s3" { bucket = "ancient" }\n}\n',
                "fresh.tf": b"# newly restored code\n",
            }
        )
    )

    result = await artifacts.restore_code(
        {"session_id": SESSION, "storage": STORAGE_FS, "locator": locator}, workspace_root=root
    )

    assert result["restored"] == ["fresh.tf"]
    assert state_backend.GEN_BACKEND_FILENAME in result["skipped"]
    surviving = generated.read_text(encoding="utf-8")
    assert "ancient" not in surviving, "a stale backend block must never win"
    assert surviving.startswith("terraform {")


async def test_caps_truncate_and_record(ws: Tuple[str, Path]) -> None:
    """More HCL than the cap allows: truncate, but SAY SO in the manifest."""
    root, workspace = ws
    for index in range(MAX_CODE_FILES + 5):
        (workspace / f"many_{index:04d}.tf").write_text("# small\n", encoding="utf-8")
    adapter = FakeAdapter(results=[{"next_seq": 1}, None])

    descriptor = await artifacts.capture_snapshot(
        session_id=SESSION, workspace_root=root, adapter=adapter
    )

    assert descriptor["code"]["file_count"] == MAX_CODE_FILES
    assert descriptor["code"]["truncated"] is True
    manifest = json.loads((Path(root) / descriptor["locator"] / MEMBER_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["code"]["truncated"] is True
    # 205 freshly written files PLUS the three the fixture already carried.
    assert manifest["code"]["truncated_remaining"] == (MAX_CODE_FILES + 5 + 3) - MAX_CODE_FILES
    assert len(manifest["code"]["files"]) == MAX_CODE_FILES
    assert adapter.writes()[0]["params"]["code_file_count"] == MAX_CODE_FILES


# ---------------------------------------------------------------------------
# Migration shape (cheap, and it keeps the ledger honest about its own DDL)
# ---------------------------------------------------------------------------


def test_migration_031_shape() -> None:
    """Migration 031 chains onto 030 and owns exactly the rollback ledger."""
    path = BACKEND_ROOT / "migrations" / "versions" / "031_rollback_artifacts.py"
    assert path.is_file(), "migration 031_rollback_artifacts.py must exist"
    raw = path.read_text(encoding="utf-8")
    # The DDL interpolates a ``_TABLE`` constant (spelling the identifier once is
    # the point of the constant), so the placeholder is RESOLVED before the
    # literal-substring assertions below - otherwise the test would police the
    # formatting instead of the schema.
    text = raw.replace("{_TABLE}", "rollback_artifacts")

    assert 'revision = "031"' in raw
    assert 'down_revision = "030"' in text
    assert "CREATE TABLE IF NOT EXISTS rollback_artifacts" in text
    assert "DROP TABLE IF EXISTS rollback_artifacts" in text
    for constraint in (
        "uq_rollback_artifacts_seq",
        "ck_rollback_artifacts_purpose",
        "ck_rollback_artifacts_storage",
    ):
        assert constraint in text, f"migration 031 is missing constraint {constraint}"
    for index in ("idx_rollback_artifacts_project_created", "idx_rollback_artifacts_session_created"):
        assert index in text
        assert f"DROP INDEX IF EXISTS {index}" in text
