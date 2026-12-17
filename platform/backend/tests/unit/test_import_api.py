# SPDX-License-Identifier: MPL-2.0
"""F6.1 brownfield import API + discovery-service tests — no DB, no broker, no boto.

Doubling strategy cloned from ``tests/unit/test_autonomy_api.py``: a MINIMAL
FastAPI app carrying ONLY :mod:`routers.import_` (mounted under its production
``/api/import`` prefix), the auth seam overridden per scenario, and a STRICT
fake adapter that recognises every statement the router AND the service issue
by a distinctive substring. Anything else raises ``AssertionError`` — a query
that grows without being taught here must fail loudly, not pass vacuously.

The boto side is doubled the same way: a :class:`FakeWorld` hands out tiny
clients implementing ONLY the calls the collectors make, so the whole
orchestration (credential resolution -> secret read -> assume-role -> eight
collectors -> inventory persistence -> status transitions) runs offline in
milliseconds. The seams swapped are
``services.import_discovery.default_session_factory`` /
``default_secret_reader``; the router resolves them by ATTRIBUTE LOOKUP at call
time, so patching the service module is exactly what production would do.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_import_api.py -q
"""

import json
import re
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.import_ as import_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import import_discovery as svc  # noqa: E402
from services.cloud_adapters.aws import AWS_REGIONS  # noqa: E402

MIGRATION_FILE = BACKEND_ROOT / "migrations" / "versions" / "032_import_sessions.py"

OWNER = {"uid": "uid-owner", "email": "owner@example.com"}
ADMIN = {"uid": "uid-admin", "email": "admin@example.com"}
MEMBER = {"uid": "uid-member", "email": "member@example.com"}

PROJECT = "proj-1"
CRED_ID = "cred-1"
ACCOUNT = "123456789012"
REGION = "us-east-1"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/iacgenie-import"
EXTERNAL_ID = "ext-42"

#: The production credential->boto factory, grabbed before any test swaps it.
_REAL_SESSION_FACTORY = svc.default_session_factory


SECRET_PAYLOAD: Dict[str, Any] = {
    "role_arn": ROLE_ARN,
    "external_id": EXTERNAL_ID,
    "access_key_id": "AKIAIOSFODNN7EXAMPLE",
    "secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
}

#: Totals the canned boto world must produce (guards the fixtures themselves).
EXPECTED_COUNTS: Dict[str, int] = {
    "ec2": 6,
    "s3": 2,
    "iam": 3,
    "lambda": 1,
    "rds": 1,
    "dynamodb": 2,
    "sqs": 2,
    "sns": 2,
}
EXPECTED_TOTAL = sum(EXPECTED_COUNTS.values())


# ---------------------------------------------------------------------------
# Fake boto world
# ---------------------------------------------------------------------------


class ClientErrorLike(Exception):
    """Stand-in for ``botocore.exceptions.ClientError`` (collectors must not care)."""


def _columns_of(statement: str) -> tuple:
    body = statement[len("SELECT ") : statement.index(" FROM ")]
    return tuple(chunk.strip() for chunk in body.split(","))


def _honours_filters(entry: Dict[str, Any], filters: Any) -> bool:
    """Emulate AWS SERVER-SIDE tag filtering (what native ``Filters`` means).

    An entry without the requested tag does not match -- the fake must behave
    like the real API here, otherwise a test would bless a scanner that forgot
    to push its predicate down.
    """
    if not filters:
        return True
    tags = {
        str(tag.get("Key")): str(tag.get("Value"))
        for tag in entry.get("Tags") or []
        if isinstance(tag, dict)
    }
    for clause in filters:
        if not isinstance(clause, dict):
            return False
        name = str(clause.get("Name") or "")
        if not name.startswith("tag:"):
            return False
        if tags.get(name[len("tag:") :], []) not in (clause.get("Values") or []):
            return False
    return True


_INSTANCES = [
    {
        "InstanceId": "i-web-1",
        "State": {"Name": "running"},
        "Tags": [{"Key": "Name", "Value": "web-1"}, {"Key": "Env", "Value": "prod"}],
    },
    {
        "InstanceId": "i-worker-1",
        "State": {"Name": "stopped"},
        "Tags": [{"Key": "Name", "Value": "worker-1"}, {"Key": "Env", "Value": "dev"}],
    },
]

_BUCKETS = [
    {
        "Name": "iacgenie-artifacts",
        "Tags": [{"Key": "Env", "Value": "prod"}, {"Key": "Team", "Value": "platform"}],
    },
    {"Name": "iacgenie-logs", "Tags": [{"Key": "Env", "Value": "dev"}]},
]


class FakeWorld:
    """Hands out fake clients and records every request made of them."""

    def __init__(self, *, broken: Optional[List[str]] = None) -> None:
        self.requested_clients: List[tuple] = []
        self.calls: List[Dict[str, Any]] = []
        self.assume_role_calls: List[Dict[str, Any]] = []
        self.broken = set(broken or [])

    def client(self, name: str, region_name: Optional[str] = None) -> Any:
        self.requested_clients.append((name, region_name))
        if name in self.broken:
            raise ClientErrorLike(f"{name} is not permitted for this role")
        return _CLIENT_CLASSES[name](self)

    def note(self, method: str, **kwargs: Any) -> None:
        self.calls.append({"method": method, **kwargs})

    def calls_for(self, method: str) -> List[Dict[str, Any]]:
        return [call for call in self.calls if call["method"] == method]


class FakeSts:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def get_caller_identity(self) -> Dict[str, Any]:
        return {"UserId": "AIDAEXAMPLE", "Account": ACCOUNT, "Arn": f"arn:aws:iam::{ACCOUNT}:root"}

    def assume_role(self, **kwargs: Any) -> Dict[str, Any]:
        self.world.assume_role_calls.append(kwargs)
        return {
            "Credentials": {
                "AccessKeyId": "ASIAEXAMPLE",
                "SecretAccessKey": "assumed-secret",
                "SessionToken": "assumed-token",
                "Expiration": "2026-12-10T00:00:00Z",
            }
        }


class FakeEc2:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def describe_instances(self, Filters: Any = None, NextToken: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("ec2.describe_instances", Filters=Filters)
        matched = [inst for inst in _INSTANCES if _honours_filters(inst, Filters)]
        return {"Reservations": [{"ReservationId": "r-1", "Instances": matched}]}

    def describe_volumes(self, Filters: Any = None, NextToken: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("ec2.describe_volumes", Filters=Filters)
        volumes = [{"VolumeId": "vol-1", "Tags": [{"Key": "Name", "Value": "data"}]}]
        return {"Volumes": [vol for vol in volumes if _honours_filters(vol, Filters)]}

    def describe_subnets(self, Filters: Any = None, NextToken: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("ec2.describe_subnets", Filters=Filters)
        subnets = [
                {"SubnetId": "subnet-1", "CidrBlock": "10.0.1.0/24", "Tags": [{"Key": "Name", "Value": "pub-a"}]}
            ]
        return {"Subnets": [row for row in subnets if _honours_filters(row, Filters)]}

    def describe_vpcs(self, Filters: Any = None, NextToken: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("ec2.describe_vpcs", Filters=Filters)
        vpcs = [{"VpcId": "vpc-1", "CidrBlock": "10.0.0.0/16", "Tags": [{"Key": "Name", "Value": "main"}]}]
        return {"Vpcs": [row for row in vpcs if _honours_filters(row, Filters)]}

    def describe_security_groups(self, Filters: Any = None, NextToken: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("ec2.describe_security_groups", Filters=Filters)
        groups = [{"GroupId": "sg-1", "GroupName": "default", "Tags": []}]
        return {"SecurityGroups": [row for row in groups if _honours_filters(row, Filters)]}


class FakeS3:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def list_buckets(self, **_: Any) -> Dict[str, Any]:
        self.world.note("s3.list_buckets")
        return {"Buckets": [{"Name": bucket["Name"]} for bucket in _BUCKETS]}

    def get_bucket_tagging(self, Bucket: str = "", **_: Any) -> Dict[str, Any]:
        self.world.note("s3.get_bucket_tagging", Bucket=Bucket)
        for bucket in _BUCKETS:
            if bucket["Name"] == Bucket:
                return {"TagSet": bucket.get("Tags", [])}
        raise ClientErrorLike("no such bucket")


class FakeIam:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def list_roles(self, Marker: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("iam.list_roles")
        return {
            "Roles": [
                {
                    "RoleName": "ci-runner",
                    "Arn": f"arn:aws:iam::{ACCOUNT}:role/ci-runner",
                    "Tags": [{"Key": "Team", "Value": "platform"}],
                }
            ]
        }

    def list_users(self, Marker: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("iam.list_users")
        return {"Users": [{"UserName": "deploy-bot", "Arn": f"arn:aws:iam::{ACCOUNT}:user/deploy-bot"}]}

    def list_managed_policies(self, Marker: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("iam.list_managed_policies")
        # No "Tags" key at all: the collector must cope with tag-less responses.
        return {"Policies": [{"PolicyName": "ReadOnlyAccess", "Arn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}]}


class FakeLambda:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def list_functions(self, Marker: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("lambda.list_functions")
        return {
            "Functions": [
                {
                    "FunctionName": "nightly-rollup",
                    "FunctionArn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:nightly-rollup",
                }
            ]
        }


class FakeRds:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def describe_db_instances(self, Filters: Any = None, Marker: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("rds.describe_db_instances", Filters=Filters)
        instances = [
            {
                "DBInstanceIdentifier": "orders-db",
                "DBInstanceArn": f"arn:aws:rds:{REGION}:{ACCOUNT}:db:orders-db",
                "Engine": "postgres",
            }
        ]
        return {
            "DBInstances": [row for row in instances if _honours_filters(row, Filters)]
        }


class FakeDynamoDb:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def list_tables(self, ExclusiveStartTableName: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("dynamodb.list_tables")
        return {"TableNames": ["orders", "sessions"]}


class FakeSqs:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def list_queues(self, NextToken: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("sqs.list_queues")
        return {
            "QueueUrls": [
                f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/orders-jobs",
                f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/audit-events",
            ]
        }


class FakeSns:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world

    def list_topics(self, NextToken: Any = None, **_: Any) -> Dict[str, Any]:
        self.world.note("sns.list_topics")
        return {
            "Topics": [
                {"TopicArn": f"arn:aws:sns:{REGION}:{ACCOUNT}:alerts"},
                {"TopicArn": f"arn:aws:sns:{REGION}:{ACCOUNT}:audits"},
            ]
        }


_CLIENT_CLASSES: Dict[str, Any] = {
    "sts": FakeSts,
    "ec2": FakeEc2,
    "s3": FakeS3,
    "iam": FakeIam,
    "lambda": FakeLambda,
    "rds": FakeRds,
    "dynamodb": FakeDynamoDb,
    "sqs": FakeSqs,
    "sns": FakeSns,
}


class FakeSessionFactory:
    """Callable stand-in for ``default_session_factory`` (3 positional params)."""

    def __init__(self, world: FakeWorld) -> None:
        self.world = world
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, payload: dict, kind: str, region: str) -> Any:
        self.calls.append({"payload": dict(payload), "kind": kind, "region": region})
        return self.world


class ExplodingSessionFactory:
    """Credential-layer failure: must abort the session, not degrade politely."""

    def __call__(self, payload: dict, kind: str, region: str) -> Any:  # noqa: ARG002
        raise ClientErrorLike("STS is unreachable")


# ---------------------------------------------------------------------------
# Fake adapter (STRICT: unknown SQL is a test failure, never a silent pass)
# ---------------------------------------------------------------------------


class FakeImportAdapter:
    """Positional-tuple fake covering every statement F6.1 issues."""

    def __init__(self) -> None:
        self.roster = [
            {"user_id": ADMIN["uid"], "role": "admin", "email": ADMIN["email"]},
            {"user_id": MEMBER["uid"], "role": "member", "email": MEMBER["email"]},
        ]
        self.credentials: Dict[str, Dict[str, Any]] = {
            CRED_ID: {
                "id": CRED_ID,
                "user_id": OWNER["uid"],
                "project_id": PROJECT,
                "name": "aws-production",
                "provider": "aws",
                "kind": "aws_assume_role",
                "is_active": True,
            }
        }
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.inventory: List[Dict[str, Any]] = []
        self.audit_entries: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []
        self._counter = 0

    # -- authorisation probes ---------------------------------------------
    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        if uid == OWNER["uid"]:
            return {"id": project_id, "owner": uid}
        return None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        return list(self.roster)

    # -- typed audit path --------------------------------------------------
    async def create_audit_log(self, user_id: str, log: Dict[str, Any]) -> str:
        self._counter += 1
        entry_id = f"audit-{self._counter}"
        self.audit_entries.append({"id": entry_id, "user_id": user_id, **log})
        return entry_id

    # -- driver surface ----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("INSERT INTO import_sessions"):
            self._insert_session(params)
            return []
        if statement.startswith("UPDATE import_sessions"):
            self._update_session(statement, params)
            return []
        if statement.startswith("DELETE FROM import_inventory"):
            self.inventory = [row for row in self.inventory if row["session_id"] != params["session_id"]]
            return []
        if statement.startswith("INSERT INTO import_inventory"):
            self.inventory.append(dict(params))
            return []
        if statement.startswith("SELECT ") and "FROM import_inventory" in statement:
            return self._select_inventory(statement, params)
        if statement.startswith("SELECT ") and "FROM import_sessions" in statement:
            return self._select_sessions(statement, params)
        if statement.startswith("SELECT ") and "FROM cloud_credentials" in statement:
            return self._select_credential(params)
        if statement.startswith("INSERT INTO audit_logs"):
            self.audit_entries.append(dict(params))
            return []
        raise AssertionError(f"unexpected SQL: {statement}")

    # -- table emulations ---------------------------------------------------
    def _insert_session(self, params: Dict[str, Any]) -> None:
        self.sessions[str(params["id"])] = dict(params)

    def _update_session(self, statement: str, params: Dict[str, Any]) -> None:
        row = self.sessions.get(str(params.get("id")))
        if row is None:
            return
        literal = re.search(r"SET status = '([a-z_]+)'", statement)
        if literal:
            row["status"] = literal.group(1)
        elif "status = %(status)s" in statement:
            row["status"] = params.get("status")
        for column in ("errors", "summary_counts", "total_resources", "updated_at"):
            if f"{column} = %({column})s" in statement:
                row[column] = params.get(column)

    def _select_sessions(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        if "WHERE project_id =" in statement:
            rows = [row for row in self.sessions.values() if row.get("project_id") == params.get("pid")]
            rows.sort(key=lambda row: str(row.get("created_at")), reverse=True)
            limit = int(params.get("lim") or 50)
            return [tuple(row.get(column) for column in columns) for row in rows[:limit]]
        row = self.sessions.get(str(params.get("id")))
        return [] if row is None else [tuple(row.get(column) for column in columns)]

    def _select_inventory(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        rows = [row for row in self.inventory if row.get("session_id") == params.get("sid")]
        if "AND service =" in statement:
            rows = [row for row in rows if row.get("service") == params.get("service")]
        if "AND selected =" in statement:
            rows = [row for row in rows if bool(row.get("selected")) is bool(params.get("selected"))]
        rows.sort(key=lambda row: (str(row.get("service")), str(row.get("resource_type")), str(row.get("cloud_id"))))
        return [tuple(row.get(column) for column in columns) for row in rows]

    def _select_credential(self, params: Dict[str, Any]) -> List[Any]:
        row = self.credentials.get(str(params.get("ref")))
        if row is None or row.get("project_id") != params.get("pid"):
            return []
        columns = ("id", "user_id", "project_id", "name", "provider", "kind", "is_active")
        return [tuple(row.get(column) for column in columns)]

    # -- conveniences -------------------------------------------------------
    def only_session(self) -> Dict[str, Any]:
        assert len(self.sessions) == 1, f"expected exactly one session, got {sorted(self.sessions)}"
        return next(iter(self.sessions.values()))

    def mark_selected(self, index: int = 0) -> None:
        self.inventory[index]["selected"] = True


# ---------------------------------------------------------------------------
# App/client factory
# ---------------------------------------------------------------------------


def build_client(adapter: Any, user: Dict[str, Any]) -> TestClient:
    app = FastAPI()
    app.include_router(import_router_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user)
    app.dependency_overrides[import_router_mod.get_import_adapter] = lambda: adapter
    return TestClient(app, raise_server_exceptions=True)


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch) -> FakeWorld:
    """Swap the boto + OpenBao seams for the duration of one test."""
    fake_world = FakeWorld()
    factory = FakeSessionFactory(fake_world)
    monkeypatch.setattr(svc, "default_session_factory", factory)

    def fake_secret_reader(tenant_id: str, secret_name: str, provider: str = "aws") -> dict:
        fake_world.note("secret.read", tenant=tenant_id, secret=secret_name, provider=provider)
        return dict(SECRET_PAYLOAD)

    monkeypatch.setattr(svc, "default_secret_reader", fake_secret_reader)
    return fake_world


@pytest.fixture()
def adapter() -> FakeImportAdapter:
    return FakeImportAdapter()


def post_session(client: TestClient, **overrides: Any) -> Any:
    body: Dict[str, Any] = {"project_id": PROJECT, "cloud_account_ref": CRED_ID, "region": REGION}
    body.update(overrides)
    return client.post("/api/import/sessions", json=body)


def create_scanned_session(
    adapter: FakeImportAdapter, world: FakeWorld, user: Any = OWNER, **overrides: Any
) -> Dict[str, Any]:
    """POST a session inline and return its API view."""
    response = post_session(build_client(adapter, user), **overrides)
    assert response.status_code == 201, response.text
    return response.json()


class _RecordingBotoSession:
    """Stand-in for ``boto3.session.Session`` (records ctor kwargs, hands out clients)."""

    def __init__(self, world: FakeWorld, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.world = world

    def client(self, name: str, region_name: Optional[str] = None) -> Any:
        return self.world.client(name, region_name=region_name)


def install_fake_boto3(monkeypatch: pytest.MonkeyPatch, world: FakeWorld) -> List[_RecordingBotoSession]:
    """Put a fake ``boto3`` on ``sys.modules`` so the REAL factory can run offline.

    ``services.import_discovery`` imports boto3 lazily INSIDE the factory, which
    is exactly what makes this possible: swapping the module lets the
    production code path execute against doubles instead of the wire.
    """
    built: List[_RecordingBotoSession] = []

    def session_ctor(**kwargs: Any) -> _RecordingBotoSession:
        session = _RecordingBotoSession(world, **kwargs)
        built.append(session)
        return session

    module = types.ModuleType("boto3")
    module.session = types.SimpleNamespace(Session=session_ctor)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", module)
    return built


# ---------------------------------------------------------------------------
# Regions + availability
# ---------------------------------------------------------------------------


def test_regions_returns_the_curated_list(adapter, world):
    client = build_client(adapter, MEMBER)
    response = client.get("/api/import/regions")
    assert response.status_code == 200
    assert response.json() == {"regions": list(AWS_REGIONS), "curated": True}


def test_reads_without_database_are_503(world):
    client = build_client(None, OWNER)
    response = client.get("/api/import/sessions", params={"project_id": PROJECT})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


def test_strict_fake_shouts_about_unexpected_sql(world):
    adapter = FakeImportAdapter()
    with pytest.raises(AssertionError, match="unexpected SQL"):
        adapter._handle("SELECT nope FROM nowhere", {})


# ---------------------------------------------------------------------------
# Happy path — inline scan
# ---------------------------------------------------------------------------


def test_inline_scan_creates_a_scanned_session(adapter, world):
    body = create_scanned_session(adapter, world)
    assert body["status"] == "scanned"
    assert body["projectId"] == PROJECT
    assert body["cloudAccountRef"] == CRED_ID
    assert body["region"] == REGION
    assert body["summaryCounts"] == EXPECTED_COUNTS
    assert body["totalResources"] == EXPECTED_TOTAL
    assert sum(body["summaryCounts"].values()) == body["totalResources"]
    assert body["errors"] == []
    assert body["createdBy"] == OWNER["uid"]


def test_inline_scan_persists_inventory_grouped_by_service(adapter, world):
    body = create_scanned_session(adapter, world)
    assert len(adapter.inventory) == EXPECTED_TOTAL
    grouped: Dict[str, int] = {}
    for row in adapter.inventory:
        grouped[row["service"]] = grouped.get(row["service"], 0) + 1
    assert grouped == EXPECTED_COUNTS
    instances = [row for row in adapter.inventory if row["resource_type"] == "instance"]
    assert sorted(row["cloud_id"] for row in instances) == ["i-web-1", "i-worker-1"]
    assert all(row["selected"] is False for row in adapter.inventory)
    assert all(json.loads(row["tags_json"]) for row in instances)
    assert body["id"] == adapter.only_session()["id"]


def test_inline_scan_requests_a_regional_client_per_service(adapter, world):
    create_scanned_session(adapter, world)
    requested = {name for name, _region in world.requested_clients}
    assert {"ec2", "s3", "iam", "lambda", "rds", "dynamodb", "sqs", "sns"} <= requested
    # IAM is a GLOBAL namespace: it must be requested WITHOUT a region.
    iam_regions = [region for name, region in world.requested_clients if name == "iam"]
    assert iam_regions == [None]


def test_inline_scan_audits_the_creation(adapter, world):
    create_scanned_session(adapter, world)
    creations = [entry for entry in adapter.audit_entries if entry.get("action") == "import.session.created"]
    assert len(creations) == 1
    assert creations[0]["resource_type"] == "import_session"
    assert creations[0]["details"]["cloud_account_ref"] == CRED_ID


def test_service_subset_limits_the_scan(adapter, world):
    body = create_scanned_session(adapter, world, services=["ec2", "s3"])
    assert body["servicesRequested"] == ["ec2", "s3"]
    assert body["summaryCounts"] == {"ec2": EXPECTED_COUNTS["ec2"], "s3": EXPECTED_COUNTS["s3"]}
    assert {row["service"] for row in adapter.inventory} == {"ec2", "s3"}


def test_admin_may_also_open_a_session(adapter, world):
    body = create_scanned_session(adapter, world, user=ADMIN)
    assert body["status"] == "scanned"
    assert body["createdBy"] == ADMIN["uid"]


# ---------------------------------------------------------------------------
# Inventory reads
# ---------------------------------------------------------------------------


def test_inventory_lists_rows_with_by_service_counts(adapter, world):
    body = create_scanned_session(adapter, world)
    response = build_client(adapter, MEMBER).get(f"/api/import/sessions/{body['id']}/inventory")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == EXPECTED_TOTAL
    assert payload["byService"] == EXPECTED_COUNTS
    first = payload["resources"][0]
    assert set(first) == {
        "id",
        "sessionId",
        "service",
        "resourceType",
        "cloudId",
        "name",
        "arn",
        "region",
        "tags",
        "selected",
        "discoveredAt",
    }
    assert isinstance(first["tags"], dict)


def test_inventory_service_filter(adapter, world):
    body = create_scanned_session(adapter, world)
    response = build_client(adapter, MEMBER).get(
        f"/api/import/sessions/{body['id']}/inventory", params={"service": "ec2"}
    )
    payload = response.json()
    assert payload["total"] == EXPECTED_COUNTS["ec2"]
    assert payload["byService"] == {"ec2": EXPECTED_COUNTS["ec2"]}
    assert {row["service"] for row in payload["resources"]} == {"ec2"}


def test_inventory_selected_filter(adapter, world):
    body = create_scanned_session(adapter, world)
    adapter.mark_selected(0)
    adapter.mark_selected(1)
    payload = build_client(adapter, MEMBER).get(
        f"/api/import/sessions/{body['id']}/inventory", params={"selected": "true"}
    ).json()
    assert payload["total"] == 2
    assert all(row["selected"] for row in payload["resources"])
    unselected = build_client(adapter, MEMBER).get(
        f"/api/import/sessions/{body['id']}/inventory", params={"selected": "false"}
    ).json()
    assert unselected["total"] == EXPECTED_TOTAL - 2


def test_inventory_of_an_unknown_session_is_404(adapter, world):
    response = build_client(adapter, MEMBER).get("/api/import/sessions/ghost/inventory")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "IMPORT_SESSION_NOT_FOUND"


def test_get_session_round_trips(adapter, world):
    body = create_scanned_session(adapter, world)
    response = build_client(adapter, MEMBER).get(f"/api/import/sessions/{body['id']}")
    assert response.status_code == 200
    fetched = response.json()
    assert fetched["status"] == "scanned"
    assert fetched["summaryCounts"] == EXPECTED_COUNTS
    assert fetched["totalResources"] == EXPECTED_TOTAL


def test_get_unknown_session_is_404(adapter, world):
    response = build_client(adapter, MEMBER).get("/api/import/sessions/ghost")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "IMPORT_SESSION_NOT_FOUND"


def test_list_sessions_is_newest_first_and_clamps_the_limit(adapter, world):
    create_scanned_session(adapter, world)
    response = build_client(adapter, MEMBER).get(
        "/api/import/sessions", params={"project_id": PROJECT, "limit": 5000}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert payload["sessions"][0]["status"] == "scanned"
    limiter = [call for call in adapter.calls if "LIMIT" in call["sql"]]
    assert limiter and limiter[-1]["params"]["lim"] == 200


def test_list_sessions_requires_project_id(adapter, world):
    response = build_client(adapter, MEMBER).get("/api/import/sessions")
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "PROJECT_ID_REQUIRED"


# ---------------------------------------------------------------------------
# Tag filters — native where possible, LOUD where impossible
# ---------------------------------------------------------------------------


def test_ec2_collector_receives_native_tag_filters(adapter, world):
    create_scanned_session(adapter, world, tag_filters={"Env": "prod"})
    seen = world.calls_for("ec2.describe_instances")[0]["Filters"]
    assert seen == [{"Name": "tag:Env", "Values": ["prod"]}]
    rds_seen = world.calls_for("rds.describe_db_instances")[0]["Filters"]
    assert rds_seen == [{"Name": "tag:Env", "Values": ["prod"]}]


def test_tag_filters_narrow_client_side_services(adapter, world):
    body = create_scanned_session(adapter, world, services=["s3"], tag_filters={"Env": "prod"})
    assert body["summaryCounts"] == {"s3": 1}
    assert [row["cloud_id"] for row in adapter.inventory] == ["iacgenie-artifacts"]


def test_tag_filters_fail_loud_for_services_that_cannot_evaluate_them(adapter, world):
    """Asked-for filters on tag-blind services are REFUSED, never approximated.

    With nothing else requested, every service is refused, so the session ends
    up FAILED (empty counts + a real error ledger) rather than pretending to be
    an empty success.
    """
    body = create_scanned_session(
        adapter, world, services=["lambda", "dynamodb", "sqs", "sns"], tag_filters={"Env": "prod"}
    )
    assert body["status"] == "failed"
    assert body["summaryCounts"] == {}
    assert body["totalResources"] == 0
    assert adapter.inventory == []
    offenders = {entry["service"] for entry in body["errors"]}
    assert offenders == {"lambda", "dynamodb", "sqs", "sns"}
    for entry in body["errors"]:
        assert "not evaluable" in entry["error"]
    # Refused UP FRONT: none of those clients was ever contacted.
    contacted = {name for name, _region in world.requested_clients}
    assert not ({"lambda", "dynamodb", "sqs", "sns"} & contacted)


def test_tag_blind_refusal_does_not_sink_a_wider_scan(adapter, world):
    """Mixed request: tag-aware services still land, the blind ones complain."""
    body = create_scanned_session(
        adapter, world, services=["ec2", "s3", "sns"], tag_filters={"Env": "prod"}
    )
    assert body["status"] == "scanned"
    # EC2's native filter keeps only the Env=prod instance; S3's client-side
    # filter keeps only the prod bucket; SNS refuses outright.
    assert body["summaryCounts"] == {"ec2": 1, "s3": 1}
    assert [entry["service"] for entry in body["errors"]] == ["sns"]


# ---------------------------------------------------------------------------
# Failure containment
# ---------------------------------------------------------------------------


def test_one_failing_service_does_not_sink_the_session(adapter, world, monkeypatch: pytest.MonkeyPatch):
    world.broken.add("iam")
    body = create_scanned_session(adapter, world)
    assert body["status"] == "scanned"
    failures = [entry for entry in body["errors"] if entry["service"] == "iam"]
    assert len(failures) == 1
    assert "not permitted" in failures[0]["error"]
    assert "iam" not in body["summaryCounts"]
    assert body["totalResources"] == EXPECTED_TOTAL - EXPECTED_COUNTS["iam"]
    assert {row["service"] for row in adapter.inventory} != {"iam"}


def test_total_failure_marks_the_session_failed(adapter, world):
    """Every collector dying is a FAILED session, reported truthfully as 201.

    The session row EXISTS (creation succeeded) and its body says so: status
    'failed' plus a per-service error ledger. 502 is reserved for the cases
    where discovery itself threw (bad credentials, dead broker).
    """
    world.broken.update(set(svc.SCAN_SERVICES))
    response = post_session(build_client(adapter, OWNER))
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "failed"
    assert body["summaryCounts"] == {}
    assert body["totalResources"] == 0
    assert len(body["errors"]) == len(svc.SCAN_SERVICES)
    assert {entry["service"] for entry in body["errors"]} == set(svc.SCAN_SERVICES)
    assert adapter.only_session()["status"] == "failed"
    assert adapter.inventory == []


def test_credential_layer_failure_aborts_instead_of_degrading(adapter, world, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        svc, "default_session_factory", ExplodingSessionFactory()
    )
    response = post_session(build_client(adapter, OWNER))
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "IMPORT_DISCOVERY_FAILED"
    assert adapter.only_session()["status"] == "failed"


# ---------------------------------------------------------------------------
# Credential resolution
# ---------------------------------------------------------------------------


def test_missing_credential_is_404(adapter, world):
    del adapter.credentials[CRED_ID]
    response = post_session(build_client(adapter, OWNER))
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "IMPORT_CREDENTIAL_NOT_FOUND"


def test_inactive_credential_is_422(adapter, world):
    adapter.credentials[CRED_ID]["is_active"] = False
    response = post_session(build_client(adapter, OWNER))
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "IMPORT_CREDENTIAL_INACTIVE"


def test_foreign_provider_credential_is_422(adapter, world):
    adapter.credentials[CRED_ID]["provider"] = "gcp"
    response = post_session(build_client(adapter, OWNER))
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "IMPORT_CREDENTIAL_WRONG_PROVIDER"


def test_assume_role_payload_reaches_sts(adapter, world, monkeypatch: pytest.MonkeyPatch):
    """End-to-end credential path: secret payload -> real factory -> STS."""
    install_fake_boto3(monkeypatch, world)
    monkeypatch.setattr(svc, "default_session_factory", _REAL_SESSION_FACTORY)
    body = create_scanned_session(adapter, world)
    assert body["status"] == "scanned"
    assert len(world.assume_role_calls) == 1
    assume = world.assume_role_calls[0]
    assert assume["RoleArn"] == ROLE_ARN
    assert assume["ExternalId"] == EXTERNAL_ID
    assert assume["RoleSessionName"] == "iacgenie-import"
    assert assume["DurationSeconds"] == 3600


def test_access_key_kind_never_touches_sts(adapter, world, monkeypatch: pytest.MonkeyPatch):
    install_fake_boto3(monkeypatch, world)
    monkeypatch.setattr(svc, "default_session_factory", _REAL_SESSION_FACTORY)
    adapter.credentials[CRED_ID]["kind"] = "aws_access_key"
    body = create_scanned_session(adapter, world)
    assert body["status"] == "scanned"
    assert world.assume_role_calls == []


def test_external_id_is_omitted_when_absent(monkeypatch: pytest.MonkeyPatch):
    world = FakeWorld()
    install_fake_boto3(monkeypatch, world)
    svc.default_session_factory({"role_arn": ROLE_ARN}, "aws_assume_role", REGION)
    assert "ExternalId" not in world.assume_role_calls[0]


def test_assumed_session_carries_the_short_lived_credentials(monkeypatch: pytest.MonkeyPatch):
    world = FakeWorld()
    built = install_fake_boto3(monkeypatch, world)
    session = svc.default_session_factory(
        {"role_arn": ROLE_ARN, "access_key_id": "AKIAEXAMPLE", "secret_access_key": "s3cret"},
        "aws_assume_role",
        REGION,
    )
    assert len(built) == 2
    assert session is built[1]
    assert built[0].kwargs == {
        "aws_access_key_id": "AKIAEXAMPLE",
        "aws_secret_access_key": "s3cret",
    }
    assert built[1].kwargs == {
        "aws_access_key_id": "ASIAEXAMPLE",
        "aws_secret_access_key": "assumed-secret",
        "aws_session_token": "assumed-token",
        "region_name": REGION,
    }


def test_access_key_session_is_built_without_sts(monkeypatch: pytest.MonkeyPatch):
    world = FakeWorld()
    built = install_fake_boto3(monkeypatch, world)
    svc.default_session_factory(
        {"access_key_id": "AKIAEXAMPLE", "secret_access_key": "s3cret"}, "aws_access_key", REGION
    )
    assert world.assume_role_calls == []
    assert len(built) == 1
    assert built[0].kwargs["region_name"] == REGION


def test_secret_is_read_once_per_scan(adapter, world):
    create_scanned_session(adapter, world)
    reads = world.calls_for("secret.read")
    assert len(reads) == 1
    assert reads[0]["tenant"] == OWNER["uid"]
    assert reads[0]["secret"] == "aws-production"
    assert reads[0]["provider"] == "aws"


# ---------------------------------------------------------------------------
# RBAC
# ---------------------------------------------------------------------------


def test_member_cannot_open_a_session(adapter, world):
    response = post_session(build_client(adapter, MEMBER))
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "IMPORT_MANAGER_REQUIRED"
    assert adapter.sessions == {}


def test_reads_are_open_to_any_authenticated_user(adapter, world):
    body = create_scanned_session(adapter, world)
    client = build_client(adapter, MEMBER)
    assert client.get("/api/import/regions").status_code == 200
    assert client.get("/api/import/sessions", params={"project_id": PROJECT}).status_code == 200
    assert client.get(f"/api/import/sessions/{body['id']}").status_code == 200
    assert client.get(f"/api/import/sessions/{body['id']}/inventory").status_code == 200


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_unknown_service_is_rejected_with_the_allowed_list(adapter, world):
    response = post_session(build_client(adapter, OWNER), services=["ec2", "oracle"])
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "UNKNOWN_IMPORT_SERVICE"
    assert detail["allowed_services"] == list(svc.SCAN_SERVICES)


def test_empty_service_list_is_rejected(adapter, world):
    response = post_session(build_client(adapter, OWNER), services=[])
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "UNKNOWN_IMPORT_SERVICE"


def test_blank_region_is_rejected(adapter, world):
    response = post_session(build_client(adapter, OWNER), region="   ")
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "REGION_REQUIRED"


@pytest.mark.parametrize("tag_filters", [{"": "prod"}, {"Env": "  "}, {" ": " "}])
def test_blank_tag_filter_parts_are_rejected(adapter, world, tag_filters: Dict[str, str]):
    response = post_session(build_client(adapter, OWNER), tag_filters=tag_filters)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "INVALID_TAG_FILTER"


def test_missing_project_reference_is_rejected(adapter, world):
    response = build_client(adapter, OWNER).post(
        "/api/import/sessions", json={"project_id": "  ", "cloud_account_ref": CRED_ID}
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "PROJECT_ID_REQUIRED"


# ---------------------------------------------------------------------------
# Async dispatch
# ---------------------------------------------------------------------------


def test_async_mode_enqueues_and_does_not_scan(adapter, world, monkeypatch: pytest.MonkeyPatch):
    dispatched: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        import_router_mod,
        "_dispatch_task",
        lambda task_name, *, kwargs: dispatched.append({"task": task_name, **kwargs}),
    )
    response = post_session(build_client(adapter, OWNER), async_mode=True)
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "pending"
    assert body["asyncMode"] is True
    assert dispatched == [{"task": "celery_worker.import_discover", "session_id": body["sessionId"]}]
    # NO inline scan happened: no boto client was ever asked for, no inventory written.
    assert world.requested_clients == []
    assert adapter.inventory == []
    assert adapter.only_session()["status"] == "pending"


def test_dispatch_failure_marks_the_session_failed(adapter, world, monkeypatch: pytest.MonkeyPatch):
    def explode(task_name: str, *, kwargs: Dict[str, Any]) -> Any:  # noqa: ARG001
        raise RuntimeError("broker is down")

    monkeypatch.setattr(import_router_mod, "_dispatch_task", explode)
    response = post_session(build_client(adapter, OWNER), async_mode=True)
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "IMPORT_DISPATCH_FAILED"
    session = adapter.only_session()
    assert session["status"] == "failed"
    assert "broker is down" in json.loads(session["errors"])[0]["error"]


# ---------------------------------------------------------------------------
# Service-level units (no HTTP)
# ---------------------------------------------------------------------------


def test_default_session_factory_refuses_foreign_kinds_before_importing_boto():
    with pytest.raises(ValueError, match="unsupported credential kind"):
        svc.default_session_factory({"foo": "bar"}, "gcp_sa_key", REGION)


def test_scan_account_reports_unknown_services_quietly_but_visibly():
    world = FakeWorld()
    outcome = svc.scan_account(
        session_factory=lambda: world, region=REGION, services=("ec2", "oracle"), tag_filters={}
    )
    assert outcome["counts"] == {"ec2": EXPECTED_COUNTS["ec2"]}
    assert [entry["service"] for entry in outcome["errors"]] == ["oracle"]


def test_run_discovery_on_an_unknown_session_raises_lookup_error(adapter):
    import asyncio

    with pytest.raises(LookupError):
        asyncio.run(svc.run_discovery(adapter=adapter, session_id="ghost"))


def test_pagination_ceiling_is_a_real_constant():
    assert svc.MAX_PAGES_PER_COLLECTOR == 20
    assert svc.TAG_FILTER_UNSUPPORTED <= set(svc.SCAN_SERVICES)
    assert set(svc.SCAN_SERVICES) == set(EXPECTED_COUNTS)


# ---------------------------------------------------------------------------
# Migration 032 sanity (grep-style, like tests/unit/test_cloud_seams.py)
# ---------------------------------------------------------------------------


def test_migration_032_chains_off_revision_031():
    sql = MIGRATION_FILE.read_text(encoding="utf-8")
    assert 'revision = "032"' in sql
    assert 'down_revision = "031"' in sql


def test_migration_032_creates_both_tables_replay_safe():
    sql = MIGRATION_FILE.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS import_sessions" in sql
    assert "CREATE TABLE IF NOT EXISTS import_inventory" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_import_sessions_project" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_import_inventory_session" in sql


def test_migration_032_pins_the_status_vocabulary_and_the_unique_resource_key():
    sql = " ".join(MIGRATION_FILE.read_text(encoding="utf-8").split())
    assert "CONSTRAINT import_sessions_statusKnown CHECK" in sql
    assert "status IN ('pending', 'scanning', 'scanned', 'failed')" in sql
    assert "CONSTRAINT uq_import_inventory_session_resource UNIQUE" in sql
    assert "UNIQUE ( session_id, service, resource_type, cloud_id )" in sql


def test_migration_032_downgrade_drops_in_reverse_order():
    sql = MIGRATION_FILE.read_text(encoding="utf-8")
    body = sql[sql.index("def downgrade"):]
    assert body.index("idx_import_inventory_session") < body.index("DROP TABLE IF EXISTS import_inventory")
    assert body.index("DROP TABLE IF EXISTS import_inventory") < body.index("DROP TABLE IF EXISTS import_sessions")
    assert "DROP INDEX IF EXISTS" in body


def test_row_map_reads_sqlalchemy_row_shape():
    """T14 (kanban t_c9685858): credential/inventory reads off live Rows stay live."""
    from _row_shape_fakes import _Row

    record = svc._row_map(_Row({"account_id": "123456789012", "region": "us-east-1"}),
                          ("account_id", "region"))
    assert record == {"account_id": "123456789012", "region": "us-east-1"}
