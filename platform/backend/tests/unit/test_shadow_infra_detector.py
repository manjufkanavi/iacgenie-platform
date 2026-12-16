# SPDX-License-Identifier: MPL-2.0
"""F2.9 Layer-B shadow infrastructure - detectors, correlation, API and wiring.

Four legs, none of which touches a network, a broker or a real database:

  1. PURE parsing/correlation - :func:`parse_aws_config_resource`, the identifier
     normaliser and :func:`partition_against_state` driven with dict constants,
     including the nasty inputs (``None``, strings, nested Config envelopes,
     secret-bearing configuration fields);
  2. the AWS leg - a scripted CLIENT stands in for boto3, proving pagination
     terminates, throttling backs off and - crucially - that a missing SDK or a
     missing credential chain yields an EMPTY RESULT rather than a traceback;
  3. the persistence leg - a fake adapter emulating ``state_addresses``,
     ``shadow_infra_snapshots`` and ``drift_events`` proves matched/shadow
     classification, the audit row lifecycle, the dedupe guards and the
     withhold-instead-of-guess rule when state cannot be read;
  4. the SURFACES - migration 040's DDL and chain, the two new router routes
     (built on a minimal FastAPI app with the usual overrides) and the Celery
     task/queue/beat wiring, because a detector nothing can trigger is a library.

The invariant that matters most is negative: an installation that never granted
Config permissions, or whose state table is unreadable, must produce ZERO findings
rather than a flooded inbox. Both directions are asserted below.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_shadow_infra_detector.py -q
"""

import ast
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
import routers.drift as drift  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import shadow_infra_detector as sid  # noqa: E402

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
SERVICE_SOURCE = Path(sid.__file__).resolve()

OPERATOR = {"uid": "uid-operator", "email": "operator@example.com", "role": "admin"}

#: The revision this card introduces and the head it chains onto.
REVISION = "040"
PARENT = "039"
MIGRATION_FILE = f"{REVISION}_shadow_infra_snapshots.py"

#: A realistic ListDiscoveredResources page (the flat spelling AWS uses).
PAGE_ONE: List[Dict[str, Any]] = [
    {
        "resourceId": "i-0aaa",
        "resourceType": "AWS::EC2::Instance",
        "resourceCreationTime": "2026-01-02T03:04:05Z",
    },
    {
        "resourceId": "sg-0bbb",
        "resourceType": "AWS::EC2::SecurityGroup",
        "tags": [{"Key": "Name", "Value": "console-made"}],
    },
]

PAGE_TWO: List[Dict[str, Any]] = [
    {
        "resourceId": "bucket-shadow",
        "resourceType": "AWS::S3::Bucket",
        "arn": "arn:aws:s3:::bucket-shadow",
    },
]


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeConfigClient:
    """Scripted stand-in for ``boto3.client('config')``.

    Pages are handed out in order; an exhausted script raises, so a paginator
    that forgot to stop fails loudly instead of looping into a green test.
    """

    def __init__(
        self,
        pages: Optional[List[Tuple[List[Dict[str, Any]], str]]] = None,
        *,
        failures: Optional[List[BaseException]] = None,
    ) -> None:
        self.pages = list(pages or [])
        self.failures = list(failures or [])
        self.calls: List[Dict[str, Any]] = []

    def list_discovered_resources(self, **params: Any) -> Dict[str, Any]:
        self.calls.append(dict(params))
        if self.failures:
            raise self.failures.pop(0)
        if not self.pages:
            raise AssertionError("paginator asked for a page beyond the script")
        rows, token = self.pages.pop(0)
        response: Dict[str, Any] = {"resourceIdentifiers": list(rows)}
        if token:
            response["NextToken"] = token
        return response


class FakeShadowAdapter:
    """Emulates the three tables F2.9 reads or writes, and nothing else.

    Speaks POSITIONAL tuples (the harder driver opinion) and raises on
    unrecognized SQL, so a service that sprouted another query fails here rather
    than passing vacuously against a permissive double.
    """

    def __init__(
        self,
        *,
        identities: Optional[List[Tuple[Optional[str], Optional[str]]]] = None,
        fail_state: Optional[BaseException] = None,
        fail_writes: Optional[BaseException] = None,
        existing_events: Optional[List[Dict[str, Any]]] = None,
        org_for_project: Optional[str] = "org-alpha",
    ) -> None:
        self.identities = list(identities or [])
        self.fail_state = fail_state
        self.fail_writes = fail_writes
        #: T1 mission D-1: ``projects.org_id`` emulation for the tenant-anchor
        #: lookup the service performs once per scan (migration 041).
        self.org_for_project = org_for_project
        #: Rows already in ``drift_events`` (id, workspace, source, scan_id,
        #: status, attribute_diff) - the dedupe probes read these.
        self.existing_events = list(existing_events or [])
        self.snapshots: Dict[str, Dict[str, Any]] = {}
        self.events: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []

    # -- driver surface -----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("SELECT org_id FROM projects WHERE id"):
            org = self.org_for_project
            return [] if org is None else [(org,)]

        if statement.startswith("SELECT cloud_id, arn FROM state_addresses"):
            if self.fail_state is not None:
                raise self.fail_state
            return [(cloud_id, arn) for cloud_id, arn in self.identities]

        if statement.startswith("SELECT COUNT(*) FROM drift_events WHERE scan_id"):
            snapshot_id = str(params.get("snapshot_id") or "")
            hits = [row for row in self.existing_events + self.events if row["scan_id"] == snapshot_id]
            return [(len(hits),)]

        if statement.startswith("SELECT COUNT(*) FROM drift_events"):
            needle = str(params.get("needle") or "")
            hits = [
                row
                for row in self.existing_events + self.events
                if row["workspace_id"] == str(params.get("workspace_id"))
                and row["source"] == str(params.get("source"))
                and row["status"] != "resolved"
                and needle.strip("%") in (row["attribute_diff"] or "")
            ]
            return [(len(hits),)]

        if statement.startswith("INSERT INTO shadow_infra_snapshots"):
            if self.fail_writes is not None:
                raise self.fail_writes
            self._upsert_snapshot(params)
            return []

        if statement.startswith("INSERT INTO drift_events"):
            if self.fail_writes is not None:
                raise self.fail_writes
            self.events.append(dict(params))
            return []

        raise AssertionError(f"unexpected SQL: {statement}")

    # -- emulation ----------------------------------------------------------
    def _upsert_snapshot(self, params: Dict[str, Any]) -> None:
        ident = str(params.get("id"))
        row = dict(self.snapshots.get(ident) or {})
        row.update({key: value for key, value in params.items() if value is not None})
        # COALESCE semantics: a later write never blanks a figure it does not know.
        for column in ("total_resources", "matched_resources", "shadow_resources"):
            if params.get(column) is None:
                row[column] = row.get(column)
        self.snapshots[ident] = row

    # -- inspection ---------------------------------------------------------
    def snapshot(self, ident: str) -> Dict[str, Any]:
        return dict(self.snapshots.get(ident) or {})


@pytest.fixture()
def adapter() -> FakeShadowAdapter:
    return FakeShadowAdapter()


@pytest.fixture(autouse=True)
def _isolated_buffer() -> Iterator[None]:
    """Every test sees an EMPTY discovery buffer (module state leaks otherwise)."""
    sid._reset_discovery_buffer()
    yield
    sid._reset_discovery_buffer()


@pytest.fixture()
def use_adapter(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeShadowAdapter]:
    """Point the service's lazy adapter seam at the fake."""
    fake = FakeShadowAdapter()
    monkeypatch.setattr(sid, "_adapter", lambda: fake)
    yield fake


@pytest.fixture()
def scripted_inventory(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[Dict[str, Any]]]:
    """Replace the AWS pull with a controllable list of RAW Config items."""
    items: List[Dict[str, Any]] = list(PAGE_ONE + PAGE_TWO)

    async def _fetch(*, region: str, resource_types: Any, max_results: int = 500):
        del region, resource_types, max_results
        return list(items)

    monkeypatch.setattr(sid, "_fetch_aws_config_inventory", _fetch)
    return items


# ---------------------------------------------------------------------------
# 1. PURE parsing
# ---------------------------------------------------------------------------


def test_parse_aws_config_resource_extracts_comparable_fields():
    """Pure parser handles the flat ListDiscoveredResources spelling."""
    parsed = sid.parse_aws_config_resource(PAGE_ONE[1])

    assert parsed["resource_id"] == "sg-0bbb"
    assert parsed["resource_type"] == "AWS::EC2::SecurityGroup"
    assert parsed["arn"] == ""
    assert parsed["tags"] == {"Name": "console-made"}
    assert parsed["creation_time"] == ""


def test_parse_aws_config_resource_reads_nested_envelopes():
    """Config nests the payload differently per verb; the parser peels it."""
    nested = sid.parse_aws_config_resource(
        {
            "additionalAttributes": {
                "resourceId": "i-0ccc",
                "resourceType": "AWS::EC2::Instance",
                "arn": "arn:aws:ec2:us-east-1:1:instance/i-0ccc",
            }
        }
    )

    assert nested["resource_id"] == "i-0ccc"
    assert nested["arn"].endswith("instance/i-0ccc")


def test_parse_aws_config_resource_accepts_tag_object_spelling():
    """Some verbs hand tags back as a JSON OBJECT rather than Key/Value pairs."""
    parsed = sid.parse_aws_config_resource(
        {"resourceId": "r-1", "resourceType": "AWS::S3::Bucket", "tags": {"Environment": "prod"}}
    )

    assert parsed["tags"] == {"Environment": "prod"}


def test_parse_aws_config_resource_survives_junk():
    """``None``, strings and half-empty dicts yield blanks, never tracebacks."""
    for payload in (None, "not-a-dict", [1, 2], {}, {"resourceId": "   "}):
        parsed = sid.parse_aws_config_resource(payload)
        assert parsed["resource_id"] == ""
        assert parsed["tags"] == {}


def test_normalize_resource_identifier_prefers_the_arn():
    """ARN wins when present: it is the strongest identity AWS publishes."""
    normalized = sid._normalize_resource_identifier(
        {"arn": "arn:aws:iam::1:user/root", "resource_id": "ROOT", "resource_type": "AWS::IAM::User"}
    )

    assert normalized == "arn:aws:iam::1:user/root"


def test_normalize_resource_identifier_handles_missing_arn():
    """Without an ARN the composite is id+type - a bare id CAN collide."""
    normalized = sid._normalize_resource_identifier(
        {"resource_id": "default", "resource_type": "AWS::EC2::SecurityGroup"}
    )

    assert normalized == "default|aws::ec2::securitygroup"
    assert sid._normalize_resource_identifier({"resource_id": "default"}) == "default"
    assert sid._normalize_resource_identifier({}) == ""


def test_partition_matches_on_cloud_id_and_arn():
    """Both identities a state file might have recorded are tried."""
    resources = [
        {"resource_id": "i-0aaa", "resource_type": "AWS::EC2::Instance"},
        {"resource_id": "i-0zzz", "resource_type": "AWS::EC2::Instance"},
        {
            "resource_id": "bucket-shadow",
            "resource_type": "AWS::S3::Bucket",
            "arn": "arn:aws:s3:::bucket-shadow",
        },
    ]
    known = {"i-0aaa", "arn:aws:s3:::bucket-shadow"}

    matched, shadow = sid.partition_against_state(resources, known)

    assert [entry["resource_id"] for entry in matched] == ["i-0aaa", "bucket-shadow"]
    assert [entry["resource_id"] for entry in shadow] == ["i-0zzz"]


def test_partition_with_an_empty_corpus_declares_everything_shadow():
    """A sandbox that was never refreshed HAS declared nothing - truthfully."""
    matched, shadow = sid.partition_against_state([{"resource_id": "i-1"}], set())

    assert matched == []
    assert len(shadow) == 1


def test_sanitize_configuration_drops_secrets_containers_and_long_strings():
    """The inbox renders this verbatim, so secrets and blobs must not ride along."""
    sanitized = sid.sanitize_configuration(
        {
            "instanceType": "t3.micro",
            "userPassword": "hunter2",
            "tlsCertificate": "MIID...",
            "blockDevices": [{"x": 1}],
            "hugeBlob": "y" * 500,
            "port": 22,
        }
    )

    assert sanitized["instanceType"] == "t3.micro"
    assert sanitized["port"] == 22
    assert "userPassword" not in sanitized
    assert "tlsCertificate" not in sanitized
    assert "blockDevices" not in sanitized
    assert len(sanitized["hugeBlob"]) == sid.MAX_CONFIGURATION_VALUE_LENGTH + 1
    assert sid.sanitize_configuration("nope") == {}


def test_escape_like_neutralises_wildcards():
    """An identifier containing ``_`` must match LITERALLY, not as a wildcard."""
    assert sid._escape_like("a_b%c") == "a\\_b\\%c"


# ---------------------------------------------------------------------------
# 2. The AWS leg
# ---------------------------------------------------------------------------


def test_module_never_imports_boto3_at_import_time():
    """Cold start and the unit suite must not require the SDK (house rule)."""
    tree = ast.parse(SERVICE_SOURCE.read_text(encoding="utf-8"))

    for node in tree.body:
        if isinstance(node, ast.Import):
            assert "boto3" not in {alias.name for alias in node.names}
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "") != "boto3"


def test_get_aws_client_degrades_when_the_sdk_is_absent(monkeypatch: pytest.MonkeyPatch):
    """No SDK == no inventory, and a WARNING rather than an ImportError."""
    monkeypatch.setitem(sys.modules, "boto3", None)  # forces ImportError on import

    assert sid._get_aws_client("us-east-1") is None


def test_get_aws_client_degrades_when_the_account_has_no_credentials(
    monkeypatch: pytest.MonkeyPatch,
):
    """A boto3 that explodes on construction is the same situation as no SDK."""
    stub = type(sys)("boto3")

    def _boom(**_: Any) -> Any:
        raise RuntimeError("Unable to locate credentials")

    stub.client = _boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", stub)

    assert sid._get_aws_client("us-east-1") is None


async def test_fetch_inventory_paginates_until_the_token_disappears(
    monkeypatch: pytest.MonkeyPatch,
):
    """Pagination stops on an absent NextToken - the classic infinite-loop bug."""
    client = FakeConfigClient([(PAGE_ONE, "TOKEN-1"), (PAGE_TWO, "")])
    monkeypatch.setattr(sid, "_get_aws_client", lambda region: client)

    collected = await sid._fetch_aws_config_inventory(
        region="us-east-1", resource_types=["AWS::EC2::Instance"], max_results=2
    )

    assert len(collected) == 3
    assert [call.get("nextToken", "") for call in client.calls] == ["", "TOKEN-1"]
    assert all(call["limit"] == 2 for call in client.calls)


async def test_fetch_inventory_backs_off_on_throttling_then_abandons_the_type(
    monkeypatch: pytest.MonkeyPatch,
):
    """Rate limiting slows the scan down; it does not lose the whole scan."""
    client = FakeConfigClient([], failures=[RuntimeError("Rate exceeded") for _ in range(5)])
    slept: List[float] = []
    monkeypatch.setattr(sid, "_get_aws_client", lambda region: client)
    monkeypatch.setattr(sid.asyncio, "sleep", _recorder(slept))

    collected = await sid._fetch_aws_config_inventory(
        region="us-east-1", resource_types=["AWS::EC2::Instance"]
    )

    assert collected == []
    assert len(client.calls) == sid.THROTTLE_ATTEMPTS
    assert slept == [1.0, 2.0]


def _recorder(sink: List[float]):
    """Stand-in for ``asyncio.sleep`` that records pauses instead of taking them."""

    async def _pause(seconds: float) -> None:
        sink.append(float(seconds))

    return _pause


async def test_fetch_inventory_continues_with_other_types_after_a_fault(
    monkeypatch: pytest.MonkeyPatch,
):
    """One sick resource type must not silence the other three."""
    client = FakeConfigClient([(PAGE_ONE, "")], failures=[RuntimeError("AccessDenied")])
    monkeypatch.setattr(sid, "_get_aws_client", lambda region: client)

    collected = await sid._fetch_aws_config_inventory(
        region="us-east-1",
        resource_types=["AWS::IAM::User", "AWS::EC2::Instance"],
    )

    assert [entry["resourceId"] for entry in collected] == ["i-0aaa", "sg-0bbb"]


async def test_fetch_inventory_returns_empty_without_a_client(monkeypatch: pytest.MonkeyPatch):
    """The graceful-degradation contract, stated once and for all."""
    monkeypatch.setattr(sid, "_get_aws_client", lambda region: None)

    assert await sid._fetch_aws_config_inventory(region="us-east-1", resource_types=["X"]) == []


def test_page_size_and_timeout_are_bounded_by_the_environment(
    monkeypatch: pytest.MonkeyPatch,
):
    """Junk in an env var falls back; absurd values are clamped, never obeyed."""
    monkeypatch.setenv(sid.ENV_MAX_RESULTS_PER_PAGE, "not-a-number")
    assert sid.max_results_per_page() == sid.DEFAULT_MAX_RESULTS_PER_PAGE

    monkeypatch.setenv(sid.ENV_MAX_RESULTS_PER_PAGE, "99999")
    assert sid.max_results_per_page() == sid.MAX_MAX_RESULTS_PER_PAGE

    monkeypatch.setenv(sid.ENV_TIMEOUT_SECONDS, "-5")
    assert sid.scan_timeout_seconds() == sid.DEFAULT_TIMEOUT_SECONDS


def test_empty_resource_types_mean_unset_rather_than_scan_nothing():
    """Silently scanning zero types would answer 'clean' for an unchecked estate."""
    assert sid.normalize_resource_types([]) == list(sid.DEFAULT_RESOURCE_TYPES)
    assert sid.normalize_resource_types(["  ", "AWS::S3::Bucket", "AWS::S3::Bucket"]) == [
        "AWS::S3::Bucket"
    ]


# ---------------------------------------------------------------------------
# 3. Discovery + correlation
# ---------------------------------------------------------------------------


async def test_discover_shadow_returns_empty_when_no_aws_creds(use_adapter, monkeypatch):
    """Graceful degradation: no creds = empty result, not exception."""
    monkeypatch.setattr(sid, "_get_aws_client", lambda region: None)

    result = await sid.discover_shadow_resources(workspace_id="ws-alpha")

    assert result["total_found"] == 0
    assert result["shadow_count"] == 0
    assert result["shadow_resources"] == []
    assert result["status"] == sid.SNAPSHOT_COMPLETED
    # ...and the AUDIT TRAIL still records that we looked.
    assert len(use_adapter.snapshots) == 1


async def test_discover_classifies_matched_against_shadow(use_adapter, scripted_inventory):
    """Declared resources are matched; the console-made ones are shadow."""
    use_adapter.identities = [("i-0aaa", None), (None, "arn:aws:iam::1:user/root")]

    result = await sid.discover_shadow_resources(workspace_id="ws-alpha", project_id="proj-1")

    assert result["total_found"] == 3
    assert result["matched"] == 1
    assert result["shadow_count"] == 2
    assert {entry["resource_id"] for entry in result["shadow_resources"]} == {"sg-0bbb", "bucket-shadow"}
    assert result["shadow_resources"][0]["aws_region"] == result["region"]

    snapshot = use_adapter.snapshot(result["snapshot_id"])
    assert snapshot["status"] == sid.SNAPSHOT_COMPLETED
    assert snapshot["total_resources"] == 3
    assert snapshot["matched_resources"] == 1
    assert snapshot["shadow_resources"] == 2


async def test_discover_records_the_running_row_before_it_looks(use_adapter, scripted_inventory):
    """A crash mid-scan leaves evidence: the row exists BEFORE the API call."""
    result = await sid.discover_shadow_resources(workspace_id="ws-alpha")

    statements = [call["sql"] for call in use_adapter.calls]
    assert statements[0].startswith("INSERT INTO shadow_infra_snapshots")
    assert result["snapshot_id"] in use_adapter.snapshots


async def test_discover_refuses_an_unsafe_workspace_id(use_adapter, scripted_inventory):
    """Traversal defence: a snapshot naming '../etc' poisons every read."""
    result = await sid.discover_shadow_resources(workspace_id="../../etc/passwd")

    assert result["status"] == "refused"
    assert result["error"] == "unsafe_workspace_id"
    assert use_adapter.calls == []


async def test_discover_withholds_findings_when_state_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, scripted_inventory
):
    """THE anti-flood rule: unkowable state means NOBODY is declared shadow."""
    fake = FakeShadowAdapter(fail_state=RuntimeError('relation "state_addresses" does not exist'))
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    result = await sid.discover_shadow_resources(workspace_id="ws-alpha")

    assert result["shadow_count"] == 0
    assert result["matched"] == 0
    assert result["total_found"] == 3
    assert result["error"] == "state_correlation_unavailable"
    assert fake.snapshot(result["snapshot_id"])["error_detail"] == "state_correlation_unavailable"


async def test_discover_survives_a_database_that_cannot_take_notes(
    monkeypatch: pytest.MonkeyPatch, scripted_inventory
):
    """Bookkeeping is subordinate to the scan itself."""
    fake = FakeShadowAdapter(
        identities=[("i-0aaa", None)], fail_writes=RuntimeError("database is locked")
    )
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    result = await sid.discover_shadow_resources(workspace_id="ws-alpha")

    assert result["shadow_count"] == 2
    assert result["status"] == sid.SNAPSHOT_COMPLETED


async def test_discover_discloses_a_supplied_snapshot_id(use_adapter, scripted_inventory):
    """The API mints the id its 202 quotes; the scan must honour it."""
    result = await sid.discover_shadow_resources(workspace_id="ws-alpha", snapshot_id="snap-fixed")

    assert result["snapshot_id"] == "snap-fixed"
    assert "snap-fixed" in use_adapter.snapshots


async def test_discovery_buffer_evicts_oldest_first(scripted_inventory, use_adapter):
    """Bounded memory: a long backlog cannot pin megabytes forever."""
    for position in range(sid.DISCOVERY_BUFFER_SIZE + 5):
        sid._buffer_discovery(f"snap-{position}", {"snapshot_id": f"snap-{position}"})

    assert sid._peek_discovery("snap-0") is None
    assert sid._peek_discovery(f"snap-{sid.DISCOVERY_BUFFER_SIZE + 4}") is not None
    assert len(sid._DISCOVERY_BUFFER) == sid.DISCOVERY_BUFFER_SIZE


async def test_discover_stamps_the_projects_org_onto_the_snapshot(use_adapter, scripted_inventory):
    """T1 mission D-1: the tenant anchor is resolved ONCE per scan from the
    attribution project (``projects.org_id``) and stamped on every write."""
    result = await sid.discover_shadow_resources(workspace_id="ws-alpha", project_id="proj-1")

    snapshot = use_adapter.snapshot(result["snapshot_id"])
    assert snapshot["org_id"] == "org-alpha"
    lookups = [
        call for call in use_adapter.calls if call["sql"].startswith("SELECT org_id FROM projects")
    ]
    assert len(lookups) == 1, "one resolution per scan, never per write"


async def test_unresolvable_project_leaves_the_snapshot_unattributed(
    monkeypatch: pytest.MonkeyPatch, scripted_inventory
):
    """Fail-open write, hidden read: NULL org still lands the audit row."""
    fake = FakeShadowAdapter(org_for_project=None)
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    result = await sid.discover_shadow_resources(workspace_id="ws-alpha", project_id="proj-1")

    # The fake's upsert keeps only non-NULL cells, so absence IS the NULL here.
    assert fake.snapshots[result["snapshot_id"]].get("org_id") is None


async def test_reconciled_events_carry_the_resolved_org_stamp(
    monkeypatch: pytest.MonkeyPatch, scripted_inventory
):
    """Promoted shadow findings are stamped too - same anchor, same resolver."""
    fake = FakeShadowAdapter(identities=[("i-0aaa", None)])
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    discovery = await sid.discover_shadow_resources(workspace_id="ws-alpha", project_id="proj-1")
    await sid.reconcile_shadow_findings(
        snapshot_id=discovery["snapshot_id"], workspace_id="ws-alpha"
    )

    assert fake.events, "sanity"
    for params in fake.events:
        assert params["org_id"] == "org-alpha"


# ---------------------------------------------------------------------------
# 4. Reconciliation
# ---------------------------------------------------------------------------


async def test_reconcile_writes_drift_events_for_unmatched_resources(
    monkeypatch: pytest.MonkeyPatch, scripted_inventory
):
    """Integration-shaped: mock state + ledger, verify the inserts."""
    fake = FakeShadowAdapter(identities=[("i-0aaa", None)])
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    discovery = await sid.discover_shadow_resources(workspace_id="ws-alpha", project_id="proj-1")
    summary = await sid.reconcile_shadow_findings(
        snapshot_id=discovery["snapshot_id"], workspace_id="ws-alpha"
    )

    assert summary["events_written"] == 2
    assert summary["skipped_duplicates"] == 0
    assert summary["candidates"] == 2

    written = {str(params["attribute_diff"]) for params in fake.events}
    assert len(fake.events) == 2
    assert len(written) == 2  # each finding carries its OWN evidence
    for params in fake.events:
        assert params["source"] == sid.SOURCE_AWS_CONFIG
        assert params["severity"] == sid.SHADOW_SEVERITY
        # No terraform address EXISTS for a shadow resource - inventing one would
        # manufacture a phantom for correlation and remediation to defend against.
        assert params["resource_address"] is None
        assert params["action"] is None
        assert params["status"] == "open"
        assert params["scan_id"] == discovery["snapshot_id"]
        assert params["project_id"] == "proj-1"
        evidence = json.loads(params["attribute_diff"])
        assert evidence[0]["attribute"] == "shadow_identifier"
        assert evidence[0]["before"] is None
        assert any(entry["attribute"] == "shadow_resource_type" for entry in evidence)


async def test_reconcile_is_idempotent_per_snapshot(monkeypatch: pytest.MonkeyPatch, scripted_inventory):
    """A retried task must not double-file findings (cf. drift events' guard)."""
    fake = FakeShadowAdapter()
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    discovery = await sid.discover_shadow_resources(workspace_id="ws-alpha")
    first = await sid.reconcile_shadow_findings(
        snapshot_id=discovery["snapshot_id"], workspace_id="ws-alpha"
    )
    second = await sid.reconcile_shadow_findings(
        snapshot_id=discovery["snapshot_id"], workspace_id="ws-alpha"
    )

    assert first["events_written"] == 3
    assert second["events_written"] == 0
    assert second["status"] == "already_reconciled"
    assert len(fake.events) == 3


async def test_reconcile_skips_resources_already_reported_use(
    monkeypatch: pytest.MonkeyPatch, scripted_inventory
):
    """Standing shadow infrastructure is news ONCE, not every week."""
    fake = FakeShadowAdapter(
        existing_events=[
            {
                "workspace_id": "ws-alpha",
                "source": sid.SOURCE_AWS_CONFIG,
                "scan_id": "older-scan",
                "status": "open",
                "attribute_diff": json.dumps(
                    [{"attribute": "shadow_identifier", "before": None, "after": "sg-0bbb|aws::ec2::securitygroup"}]
                ),
            }
        ]
    )
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    discovery = await sid.discover_shadow_resources(workspace_id="ws-alpha")
    summary = await sid.reconcile_shadow_findings(
        snapshot_id=discovery["snapshot_id"], workspace_id="ws-alpha"
    )

    assert summary["skipped_duplicates"] == 1
    assert summary["events_written"] == 2


async def test_reconcile_dry_run_reports_without_writing(
    monkeypatch: pytest.MonkeyPatch, scripted_inventory
):
    """``persist_events=False`` is the rehearsal an operator wants first."""
    fake = FakeShadowAdapter()
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    discovery = await sid.discover_shadow_resources(workspace_id="ws-alpha")
    summary = await sid.reconcile_shadow_findings(
        snapshot_id=discovery["snapshot_id"], workspace_id="ws-alpha", persist_events=False
    )

    assert summary["events_written"] == 3
    assert fake.events == []


async def test_reconcile_reports_an_expired_discovery(monkeypatch: pytest.MonkeyPatch):
    """Worker restart between the halves is disclosed, not disguised as zero."""
    monkeypatch.setattr(sid, "_adapter", lambda: FakeShadowAdapter())

    summary = await sid.reconcile_shadow_findings(snapshot_id="gone", workspace_id="ws-alpha")

    assert summary == {
        "events_written": 0,
        "skipped_duplicates": 0,
        "candidates": 0,
        "status": "discovery_expired",
    }


async def test_reconcile_refuses_a_foreign_workspace(monkeypatch: pytest.MonkeyPatch, scripted_inventory):
    """Findings for sandbox B must never be filed under sandbox A."""
    fake = FakeShadowAdapter()
    monkeypatch.setattr(sid, "_adapter", lambda: fake)

    discovery = await sid.discover_shadow_resources(workspace_id="ws-alpha")
    summary = await sid.reconcile_shadow_findings(
        snapshot_id=discovery["snapshot_id"], workspace_id="ws-beta"
    )

    assert summary["status"] == "workspace_mismatch"
    assert fake.events == []


async def test_a_database_less_process_claims_nothing(monkeypatch: pytest.MonkeyPatch, scripted_inventory):
    """No database is a degraded mode, never a crash - and never a verdict.

    Without ``state_addresses`` there is no declaration to correlate against, so
    rule 2 applies: the pull HAPPENS (totals are reported) but nothing is called
    shadow, and reconciliation declines to file anything.
    """
    monkeypatch.setattr(sid, "_adapter", lambda: None)

    discovery = await sid.discover_shadow_resources(workspace_id="ws-alpha")
    summary = await sid.reconcile_shadow_findings(
        snapshot_id=discovery["snapshot_id"], workspace_id="ws-alpha"
    )

    assert discovery["total_found"] == 3
    assert discovery["shadow_count"] == 0
    assert discovery["error"] == "state_correlation_unavailable"
    assert summary["events_written"] == 0


# ---------------------------------------------------------------------------
# 5. Migration 040
# ---------------------------------------------------------------------------


def _migration_text(filename: str) -> str:
    path = MIGRATIONS_DIR / filename
    assert path.exists(), f"{filename} is missing"
    return path.read_text(encoding="utf-8")


def _declarations(filename: str) -> Dict[str, Any]:
    tree = ast.parse(_migration_text(filename))
    found: Dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            try:
                found[node.targets[0].id] = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                continue
    return found


def test_migration_040_exists_and_chains_onto_the_committed_head():
    """Links, not numerals: 040 must parent onto 039 and claim its own id."""
    declarations = _declarations(MIGRATION_FILE)

    assert declarations["revision"] == REVISION
    assert declarations["down_revision"] == PARENT
    assert MIGRATION_FILE.startswith(REVISION)

    squatters = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.py")
        if path.name != MIGRATION_FILE and _declarations(path.name).get("revision") == REVISION
    ]
    assert squatters == [], f"revision {REVISION} is claimed twice: {squatters}"


def test_migration_040_creates_the_table_with_every_documented_column():
    ddl = _migration_text(MIGRATION_FILE)

    assert "CREATE TABLE IF NOT EXISTS shadow_infra_snapshots" in ddl
    for column in (
        "id                 VARCHAR NOT NULL",
        "workspace_id       VARCHAR NOT NULL",
        "project_id         VARCHAR",
        "scan_started_at    TIMESTAMP NOT NULL",
        "scan_finished_at   TIMESTAMP",
        "total_resources    INTEGER",
        "matched_resources  INTEGER",
        "shadow_resources   INTEGER",
        "status             VARCHAR NOT NULL DEFAULT 'running'",
        "error_detail       TEXT",
        "created_at         TIMESTAMP NOT NULL",
        "updated_at         TIMESTAMP NOT NULL",
        "PRIMARY KEY (id)",
    ):
        assert column in ddl, column


def test_migration_040_index_names_match_the_plan_and_the_downgrade_drops_them():
    ddl = _migration_text(MIGRATION_FILE)

    assert "ix_shadow_snapshots_ws_started" in ddl
    assert "ON shadow_infra_snapshots (workspace_id, scan_started_at DESC)" in ddl
    assert "ix_shadow_snapshots_status" in ddl
    assert "ON shadow_infra_snapshots (status, scan_started_at DESC)" in ddl

    downgrade = ddl.split("def downgrade()", 1)[1]
    assert "DROP INDEX IF EXISTS ix_shadow_snapshots_status;" in downgrade
    assert "DROP INDEX IF EXISTS ix_shadow_snapshots_ws_started;" in downgrade
    assert "DROP TABLE IF EXISTS shadow_infra_snapshots;" in downgrade


def test_migration_040_declares_no_foreign_keys():
    """Soft references are the documented house style (cf. 021/034/036/039)."""
    ddl = _migration_text(MIGRATION_FILE)

    assert "REFERENCES" not in ddl.upper()


# ---------------------------------------------------------------------------
# 6. Router surface
# ---------------------------------------------------------------------------


def _build_app(adapter: Any, user: Optional[Dict[str, Any]] = None) -> FastAPI:
    app = FastAPI()
    app.include_router(drift.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or OPERATOR)
    app.dependency_overrides[drift.get_drift_adapter] = lambda: adapter
    return app


class FakeSnapshotAdapter:
    """Only the two statements ``/shadow-infra/history`` issues."""

    def __init__(self, rows: Optional[List[Tuple[Any, ...]]] = None) -> None:
        self.rows = list(rows or [])
        self.calls: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params or {})})
        if statement.startswith("SELECT COUNT(*) FROM shadow_infra_snapshots"):
            return [(len(self.rows),)]
        if statement.startswith("SELECT id, workspace_id"):
            return list(self.rows)
        raise AssertionError(f"unexpected SQL: {statement}")

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return await self.execute_query(sql, params)


SNAPSHOT_ROW: Tuple[Any, ...] = (
    "snap-1",
    "ws-alpha",
    "proj-1",
    "2026-03-01 12:00:00",
    "2026-03-01 12:04:11",
    42,
    40,
    2,
    "completed",
    None,
    "2026-03-01 12:00:00",
    "2026-03-01 12:04:11",
)


@pytest.fixture()
def shadow_enqueues(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Record task publications instead of talking to a broker."""
    recorded: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        celery_worker.shadow_infra_detect, "delay", lambda payload: recorded.append(payload)
    )
    return recorded


def test_shadow_scan_route_queues_and_quotes_its_snapshot_id(shadow_enqueues):
    client = TestClient(_build_app(FakeSnapshotAdapter()))

    response = client.post("/api/drift/shadow-infra/scan", json={"workspace_id": "ws-alpha"})

    assert response.status_code == 202
    body = response.json()
    assert body["queued"] is True
    assert body["queue"] == "drift"
    assert body["snapshot_id"]

    assert len(shadow_enqueues) == 1
    payload = shadow_enqueues[0]
    assert payload["workspace_id"] == "ws-alpha"
    # The id the caller received IS the id the worker will report under.
    assert payload["snapshot_id"] == body["snapshot_id"]
    assert payload["regions"] == [sid.DEFAULT_REGION]
    assert payload["resource_types"] == list(sid.DEFAULT_RESOURCE_TYPES)


def test_shadow_scan_route_passes_explicit_selection_through(shadow_enqueues):
    client = TestClient(_build_app(FakeSnapshotAdapter()))

    response = client.post(
        "/api/drift/shadow-infra/scan",
        json={
            "workspace_id": "ws-alpha",
            "project_id": "proj-1",
            "regions": ["eu-west-1", "us-west-2"],
            "resource_types": ["AWS::S3::Bucket"],
        },
    )

    assert response.status_code == 202
    payload = shadow_enqueues[0]
    assert payload["regions"] == ["eu-west-1", "us-west-2"]
    assert payload["resource_types"] == ["AWS::S3::Bucket"]
    assert payload["project_id"] == "proj-1"


@pytest.mark.parametrize("workspace_id", ["", "   ", "../etc", "ws/../alpha"])
def test_shadow_scan_route_rejects_unusable_workspace_ids(workspace_id):
    client = TestClient(_build_app(FakeSnapshotAdapter()))

    response = client.post("/api/drift/shadow-infra/scan", json={"workspace_id": workspace_id})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] in {
        "SCAN_TARGET_REQUIRED",
        "UNSAFE_WORKSPACE_ID",
    }


def test_shadow_scan_route_bounds_the_region_list(shadow_enqueues):
    client = TestClient(_build_app(FakeSnapshotAdapter()))
    regions = [f"region-{position}" for position in range(drift.MAX_SHADOW_REGIONS + 1)]

    response = client.post(
        "/api/drift/shadow-infra/scan", json={"workspace_id": "ws-alpha", "regions": regions}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "TOO_MANY_SHADOW_REGIONS"
    assert shadow_enqueues == []


def test_shadow_scan_route_bounds_the_resource_type_list(shadow_enqueues):
    client = TestClient(_build_app(FakeSnapshotAdapter()))
    types = [f"AWS::Fake::{position}" for position in range(drift.MAX_SHADOW_RESOURCE_TYPES + 1)]

    response = client.post(
        "/api/drift/shadow-infra/scan", json={"workspace_id": "ws-alpha", "resource_types": types}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "TOO_MANY_SHADOW_RESOURCE_TYPES"


def test_shadow_scan_route_reports_an_unreachable_broker(monkeypatch):
    def _dead(payload: Dict[str, Any]) -> Any:
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(celery_worker.shadow_infra_detect, "delay", _dead)
    client = TestClient(_build_app(FakeSnapshotAdapter()))

    response = client.post("/api/drift/shadow-infra/scan", json={"workspace_id": "ws-alpha"})

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "SHADOW_INFRA_ENQUEUE_FAILED"


def test_shadow_history_lists_snapshots_newest_first():
    adapter = FakeSnapshotAdapter([SNAPSHOT_ROW])
    client = TestClient(_build_app(adapter))

    response = client.get("/api/drift/shadow-infra/history", params={"workspace_id": "ws-alpha"})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    snapshot = body["snapshots"][0]
    assert snapshot["id"] == "snap-1"
    assert snapshot["workspace_id"] == "ws-alpha"
    assert snapshot["total_resources"] == 42
    assert snapshot["shadow_resources"] == 2
    assert snapshot["status"] == "completed"
    assert snapshot["scan_started_at"].startswith("2026-03-01")
    assert "ORDER BY scan_started_at DESC" in adapter.calls[-1]["sql"]


def test_shadow_history_preserves_unknown_counters_as_null():
    """A scan that died mid-pagination does NOT know its totals - do not zero them."""
    row = (
        *SNAPSHOT_ROW[:5],
        None,  # total_resources
        None,  # matched_resources
        None,  # shadow_resources
        *SNAPSHOT_ROW[8:],
    )
    client = TestClient(_build_app(FakeSnapshotAdapter([row])))

    body = client.get("/api/drift/shadow-infra/history").json()

    assert body["snapshots"][0]["total_resources"] is None
    assert body["snapshots"][0]["shadow_resources"] is None


def test_shadow_history_clamps_pagination_and_validates_the_filter():
    adapter = FakeSnapshotAdapter()
    client = TestClient(_build_app(adapter))

    response = client.get(
        "/api/drift/shadow-infra/history", params={"limit": 10_000, "offset": -5}
    )

    assert response.status_code == 200
    assert adapter.calls[-1]["params"]["limit"] == drift.MAX_LIMIT
    assert adapter.calls[-1]["params"]["offset"] == 0

    refused = client.get("/api/drift/shadow-infra/history", params={"workspace_id": "../etc"})
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "UNSAFE_WORKSPACE_ID"


def test_shadow_history_without_a_database_is_an_honest_503():
    client = TestClient(_build_app(None))

    response = client.get("/api/drift/shadow-infra/history")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 7. Celery wiring (publication + routing)
# ---------------------------------------------------------------------------


def test_shadow_tasks_are_registered_and_routed_to_the_drift_queue():
    from celery_worker import celery_app

    for task_name in (
        "celery_worker.shadow_infra_detect",
        "celery_worker.shadow_infra_sweep_all",
    ):
        assert task_name in celery_app.tasks
        route = celery_app.amqp.router.route({"task": task_name}, task_name)
        assert getattr(route.get("queue"), "name", "") == celery_worker.DRIFT_TASK_QUEUE


def test_shadow_sweep_is_published_hourly_off_the_top_of_the_hour():
    from celery_worker import celery_app

    entry = celery_app.conf.beat_schedule["shadow-infra-hourly"]

    assert entry["task"] == "celery_worker.shadow_infra_sweep_all"
    assert entry["schedule"]._orig_minute == celery_worker.SHADOW_INFRA_SWEEP_MINUTE == 15
    assert entry["options"]["expires"] == celery_worker.SHADOW_INFRA_SWEEP_LEASE_SECONDS
    # Registering OUR beat evicted nobody else's.
    assert "drift-scan-all" in celery_app.conf.beat_schedule
    assert "cm-drift-sweep" in celery_app.conf.beat_schedule


def test_shadow_detect_task_skips_a_payload_without_a_workspace():
    summary = celery_worker.shadow_infra_detect.apply(kwargs={"payload": {}}).get()

    assert summary == {"status": "skipped", "error": "missing workspace_id"}


def test_shadow_sweep_only_targets_layer_b_projects(monkeypatch: pytest.MonkeyPatch):
    class ScheduleAdapter:
        def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
            return [
                ("proj-on", '{"layer_a": true, "layer_b": true}', True),
                ("proj-off", '{"layer_a": true, "layer_b": false}', True),
                ("proj-disabled", '{"layer_b": true}', False),
            ]

    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: ScheduleAdapter())
    from services.drift import scheduler

    monkeypatch.setattr(
        scheduler, "_discover_workspaces", lambda root: [("ws-b", "proj-off"), ("ws-a", "proj-on")]
    )

    assert celery_worker._shadow_infra_targets(ScheduleAdapter()) == [
        {"workspace_id": "ws-a", "project_id": "proj-on"}
    ]


def test_shadow_sweep_enqueues_one_scan_per_target(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        celery_worker,
        "_shadow_infra_targets",
        lambda adapter: [
            {"workspace_id": "ws-a", "project_id": "proj-on"},
            {"workspace_id": "ws-b", "project_id": "proj-on"},
        ],
    )
    dispatched: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        celery_worker.shadow_infra_detect, "delay", lambda payload: dispatched.append(payload)
    )

    summary = celery_worker.shadow_infra_sweep_all.apply().get()

    assert summary["targets"] == 2
    assert summary["enqueued"] == 2
    assert dispatched == [
        {"workspace_id": "ws-a", "project_id": "proj-on"},
        {"workspace_id": "ws-b", "project_id": "proj-on"},
    ]


def test_shadow_sweep_swallows_a_dead_database(monkeypatch: pytest.MonkeyPatch):
    def _explode() -> Any:
        raise RuntimeError("no database")

    monkeypatch.setattr(celery_worker, "_get_optional_adapter", _explode)

    summary = celery_worker.shadow_infra_sweep_all.apply().get()

    assert summary["enqueued"] == 0
    assert "no database" in summary["error"]
