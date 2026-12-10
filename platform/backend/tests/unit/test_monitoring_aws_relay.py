# SPDX-License-Identifier: MPL-2.0
"""F7.2 optional AWS Config relay - crypto, router and artifact tests (no DB, no AWS).

Strategy cloned from ``tests/unit/test_cm_api.py`` (minimal FastAPI app containing
only :mod:`routers.monitoring_webhooks`, ``TestClient``, ``dependency_overrides``
for BOTH the auth dependency and the db-adapter seam) and from
``tests/unit/test_budget_gate.py`` (the recording :class:`FakeAdapter`, whose
statements are normalised so assertions read like SQL rather than like escapes).

Three layers, cheapest first:

  A. pure crypto/parsing units - the signature contract and the defensive parser;
  B. router behaviour over HTTP - every documented status code and error code;
  C. ARTIFACT INTEGRITY - migration text, the customer CFN template, and the
     base64 ZIP embedded in it. Layer C exists because the template is a BUILD
     PRODUCT: its payload is regenerated from
     ``templates/cfn/lambda_forwarder.py``, so the test decodes the blob and
     compares it byte-for-byte against the source of truth. A template that lies
     about the code it deploys is worse than one that fails to deploy.

Deep YAML parsing is guarded by ``pytest.importorskip("yaml")``: PyYAML is not a
declared dependency of this backend, so a missing parser SKIPS the structural
checks instead of failing them.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_monitoring_aws_relay.py -q
"""

import base64
import hashlib
import importlib.util
import io
import json
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.monitoring_webhooks as webhooks  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import aws_config_relay as relay  # noqa: E402

OWNER = {"uid": "uid-owner", "email": "owner@example.com", "role": "owner"}
ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}

#: Comfortably above MIN_SECRET_LENGTH so tests exercise the ARMED path.
SECRET = "unit-test-shared-secret-0123456789"

WEBHOOK_PATH = "/api/monitoring/webhooks/aws-config"
STATUS_PATH = f"{WEBHOOK_PATH}/status"
TEMPLATE_PATH = f"{WEBHOOK_PATH}/template"

#: The ledger migration. Discovered by NAME, never by NUMBER: the supervising
#: agent arbitrates revision numbering at commit time (this file was drafted as
#: 020 and committed as 022 when two sibling features claimed the same slot), so
#: freezing the digits here would only manufacture failures. What must hold is
#: the CHAIN, asserted below.
MIGRATION_GLOB = "*aws_config_events*.py"
MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
CFN_TEMPLATE_PATH = BACKEND_ROOT / "templates" / "cfn" / "aws_config_relay.yaml"
HANDLER_PATH = BACKEND_ROOT / "templates" / "cfn" / "lambda_forwarder.py"
DOC_PATH = BACKEND_ROOT.parent / "docs" / "AWS_CONFIG_RELAY.md"

#: The fifteen columns store_event must populate - asserted as a SET so the test
#: survives harmless re-ordering but fails loudly if one is dropped.
EXPECTED_COLUMNS = {
    "id",
    "fingerprint",
    "project_id",
    "event_source",
    "detail_type",
    "message_type",
    "aws_account",
    "aws_region",
    "resource_type",
    "resource_id",
    "config_rule_name",
    "compliance_type",
    "signature_scheme",
    "payload_json",
    "received_at",
}

COMPLIANCE_ENVELOPE: Dict[str, Any] = {
    "version": "0",
    "id": "evt-compliance-1",
    "detail-type": "Config Rules Compliance Change",
    "source": "aws.config",
    "account": "123456789012",
    "time": "2026-01-01T00:00:00Z",
    "region": "us-east-1",
    "resources": ["arn:aws:config:us-east-1:123456789012:config-rule/config-rule-demo"],
    "detail": {
        "version": "1.3",
        "id": "evt-compliance-1",
        "detail-type": "Config Rules Compliance Change",
        "source": "aws.config",
        "awsRegion": "us-east-1",
        "awsAccountId": "123456789012",
        "configRuleName": "encrypted-volumes",
        "resourceType": "AWS::EC2::Volume",
        "resourceId": "vol-0didactic123456789",
        "messageType": "ComplianceChangeNotification",
        "newEvaluationResult": {
            "complianceType": "NON_COMPLIANT",
            "evaluationResultIdentifier": {
                "evaluationResultQualifier": {
                    "configRuleName": "encrypted-volumes",
                    "resourceType": "AWS::EC2::Volume",
                    "resourceId": "vol-0didactic123456789",
                }
            },
        },
    },
}

CONFIG_ITEM_ENVELOPE: Dict[str, Any] = {
    "version": "0",
    "id": "evt-ci-1",
    "detail-type": "Config Configuration Item Change",
    "source": "aws.config",
    "account": "123456789012",
    "time": "2026-01-01T00:00:00Z",
    "region": "eu-west-1",
    "detail": {
        "messageType": "ConfigurationItemChangeNotification",
        "configurationItem": {
            "resourceId": "b-iacgenie1234567890",
            "resourceType": "AWS::S3::Bucket",
            "awsRegion": "eu-west-1",
            "accountId": "123456789012",
            "configurationItemStatus": "OK",
        },
    },
}


@pytest.fixture(autouse=True)
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Arm the relay for every test; individual cases disarm it explicitly."""
    monkeypatch.setenv(relay.ENV_SECRET, SECRET)


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FakeAdapter:
    """Records every statement and answers the ledger's handful of queries.

    Shape borrowed from ``tests/unit/test_budget_gate.FakeAdapter``: statements
    are whitespace-normalised before matching (so the multi-line INSERT constant
    reads predictably) and rows come back as POSITIONAL tuples, the harder of the
    two shapes a driver may hand us.
    """

    def __init__(
        self,
        fingerprints: Optional[List[str]] = None,
        fail_insert: Optional[str] = None,
        explode_reads: bool = False,
    ) -> None:
        self.known_fingerprints = list(fingerprints or [])
        self.rows: List[Dict[str, Any]] = []
        self.fail_insert = fail_insert
        self.explode_reads = explode_reads
        self.statements: List[str] = []
        self.params: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.statements.append(statement)
        self.params.append(dict(params or {}))
        params = params or {}

        if self.explode_reads:
            # The ledger migration not applied (or the database is gone): EVERY
            # read fails, which is exactly the condition relay_status must absorb.
            raise RuntimeError("boom: relation \"aws_config_events\" does not exist")

        if statement.startswith("SELECT 1 FROM aws_config_events"):
            fingerprint = params.get("fingerprint")
            return [(1,)] if fingerprint in self.known_fingerprints else []

        if statement.startswith("INSERT INTO aws_config_events"):
            if self.fail_insert:
                raise RuntimeError(self.fail_insert)
            self.rows.append(dict(params))
            return None

        if statement.startswith("SELECT COUNT(*)"):
            return [(len(self.rows),)]

        if statement.startswith("SELECT COUNT(DISTINCT resource_id)"):
            return [(len({row.get("resource_id") for row in self.rows}),)]

        if statement.startswith("SELECT MAX(received_at)"):
            stamps = [row.get("received_at") for row in self.rows if row.get("received_at")]
            return [(max(stamps) if stamps else None,)]

        raise AssertionError(f"unexpected statement: {statement[:90]}")

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return await self.execute_query(sql, params)


class BrokenAdapter:
    """Writes blow up: proof that a storage fault answers 503, never a fake 200."""

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        if "SELECT 1 FROM aws_config_events" in " ".join(sql.split()):
            return []
        raise RuntimeError("boom: readonly transaction")

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return await self.execute_query(sql, params)


def _build_app(adapter: Any, user: Optional[Dict[str, Any]] = OWNER) -> FastAPI:
    """Minimal app exposing ONLY the relay router, with both seams overridden."""
    app = FastAPI()
    app.include_router(webhooks.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or OWNER)
    app.dependency_overrides[webhooks.get_monitoring_adapter] = lambda: adapter
    return app


def _client(adapter: Any, user: Optional[Dict[str, Any]] = OWNER) -> TestClient:
    return TestClient(_build_app(adapter, user), raise_server_exceptions=False)


def _signed_headers(body: bytes, secret: str = SECRET, timestamp: Optional[str] = None) -> Dict[str, str]:
    """Headers a conforming sender would produce (via the PLATFORM's own signer)."""
    ts = timestamp if timestamp is not None else str(int(time.time()))
    return {
        "Content-Type": "application/json",
        relay.HEADER_TIMESTAMP: ts,
        relay.HEADER_SIGNATURE: relay.sign_payload(secret, ts, body.decode("utf-8")),
    }


def _body(envelope: Dict[str, Any]) -> bytes:
    """Canonical compact serialization - the same discipline the Lambda follows."""
    return json.dumps(envelope, separators=(",", ":")).encode("utf-8")


def _load_module(alias: str, path: Path):
    """Import a standalone module by path (neither ``scripts/`` nor ``templates/`` is a package)."""
    spec = importlib.util.spec_from_file_location(alias, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_generator():
    """Load the blob regenerator so its pure functions can be exercised."""
    return _load_module("gen_cfn_lambda_zip", BACKEND_ROOT / "scripts" / "gen_cfn_lambda_zip.py")


# ---------------------------------------------------------------------------
# A. Cryptography + defensive parsing (pure units, no app involved)
# ---------------------------------------------------------------------------


def test_sign_then_verify_roundtrips():
    """The happy path: a signature produced by sign_payload is accepted."""
    body = _body(COMPLIANCE_ENVELOPE)
    ts = str(int(time.time()))
    headers = {relay.HEADER_TIMESTAMP: ts, relay.HEADER_SIGNATURE: relay.sign_payload(SECRET, ts, body.decode())}
    relay.verify_webhook_request(raw_body=body, headers=headers, secret=SECRET)


def test_tampered_body_is_a_signature_mismatch():
    """Byte-flipping the payload after signing must be detected."""
    body = _body(COMPLIANCE_ENVELOPE)
    ts = str(int(time.time()))
    headers = {relay.HEADER_TIMESTAMP: ts, relay.HEADER_SIGNATURE: relay.sign_payload(SECRET, ts, body.decode())}
    tampered = body[:-1] + (b"x" if body[-1:] != b"x" else b"y")
    with pytest.raises(relay.RelaySignatureError) as excinfo:
        relay.verify_webhook_request(raw_body=tampered, headers=headers, secret=SECRET)
    assert excinfo.value.code == "SIGNATURE_MISMATCH"


def test_wrong_secret_is_a_signature_mismatch():
    """Signed by somebody else's key: indistinguishable from tampering, correctly."""
    body = _body(COMPLIANCE_ENVELOPE)
    ts = str(int(time.time()))
    headers = {
        relay.HEADER_TIMESTAMP: ts,
        relay.HEADER_SIGNATURE: relay.sign_payload("someone-elses-secret-value", ts, body.decode()),
    }
    with pytest.raises(relay.RelaySignatureError) as excinfo:
        relay.verify_webhook_request(raw_body=body, headers=headers, secret=SECRET)
    assert excinfo.value.code == "SIGNATURE_MISMATCH"


@pytest.mark.parametrize("offset", (-400, 400))
def test_timestamp_outside_the_replay_window(offset: int):
    """Four hundred seconds old OR future both die: the window is symmetric."""
    body = _body(COMPLIANCE_ENVELOPE)
    now = time.time()
    ts = str(int(now + offset))
    headers = {relay.HEADER_TIMESTAMP: ts, relay.HEADER_SIGNATURE: relay.sign_payload(SECRET, ts, body.decode())}
    with pytest.raises(relay.RelaySignatureError) as excinfo:
        relay.verify_webhook_request(raw_body=body, headers=headers, secret=SECRET, now=now)
    assert excinfo.value.code == "TIMESTAMP_OUT_OF_WINDOW"


def test_missing_headers_are_reported_as_such():
    """Absent headers get their own code - not a vague mismatch."""
    with pytest.raises(relay.RelaySignatureError) as excinfo:
        relay.verify_webhook_request(raw_body=b"{}", headers={}, secret=SECRET)
    assert excinfo.value.code == "MISSING_SIGNATURE_HEADERS"

    partial = {relay.HEADER_TIMESTAMP: str(int(time.time()))}
    with pytest.raises(relay.RelaySignatureError) as excinfo:
        relay.verify_webhook_request(raw_body=b"{}", headers=partial, secret=SECRET)
    assert excinfo.value.code == "MISSING_SIGNATURE_HEADERS"


def test_unprefixed_and_unparsable_signatures_are_bad_format():
    """Wrong shape is diagnosed as FORMAT, so the sender fixes serialisation."""
    body = _body(COMPLIANCE_ENVELOPE)
    ts = str(int(time.time()))
    bare = relay.sign_payload(SECRET, ts, body.decode()).removeprefix(relay.SIGNATURE_PREFIX)
    with pytest.raises(relay.RelaySignatureError) as excinfo:
        relay.verify_webhook_request(
            raw_body=body,
            headers={relay.HEADER_TIMESTAMP: ts, relay.HEADER_SIGNATURE: bare},
            secret=SECRET,
        )
    assert excinfo.value.code == "BAD_SIGNATURE_FORMAT"

    with pytest.raises(relay.RelaySignatureError) as excinfo:
        relay.verify_webhook_request(
            raw_body=body,
            headers={
                relay.HEADER_TIMESTAMP: ts,
                relay.HEADER_SIGNATURE: f"{relay.SIGNATURE_PREFIX}not-hex-at-all-zz",
            },
            secret=SECRET,
        )
    assert excinfo.value.code == "BAD_SIGNATURE_FORMAT"


def test_header_names_are_case_insensitive():
    """HTTP header casing is not the sender's business."""
    body = _body(CONFIG_ITEM_ENVELOPE)
    ts = str(int(time.time()))
    signature = relay.sign_payload(SECRET, ts, body.decode())
    headers = {
        "X-IaCGenie-TIMESTAMP": ts,
        relay.HEADER_SIGNATURE.lower(): signature,
    }
    relay.verify_webhook_request(raw_body=body, headers=headers, secret=SECRET)


def test_replay_window_boundary_is_exactly_three_hundred_seconds():
    """Boundary honesty: 300s inclusive, 301s rejected.

    ``now`` is pinned to a whole second so the delta is EXACTLY 300/301 rather
    than 300.7 because of truncation - a boundary test that rounds in its favour
    proves nothing.
    """
    body = _body(COMPLIANCE_ENVELOPE)
    now = float(int(time.time()))
    for delta, expected in ((300, None), (301, "TIMESTAMP_OUT_OF_WINDOW")):
        ts = str(int(now) - delta)
        headers = {
            relay.HEADER_TIMESTAMP: ts,
            relay.HEADER_SIGNATURE: relay.sign_payload(SECRET, ts, body.decode()),
        }
        if expected is None:
            relay.verify_webhook_request(raw_body=body, headers=headers, secret=SECRET, now=now)
        else:
            with pytest.raises(relay.RelaySignatureError) as excinfo:
                relay.verify_webhook_request(
                    raw_body=body, headers=headers, secret=SECRET, now=now
                )
            assert excinfo.value.code == expected


def test_weak_or_absent_secret_disables_the_relay(monkeypatch: pytest.MonkeyPatch):
    """A placeholder secret is reported as ABSENT, not honoured."""
    monkeypatch.delenv(relay.ENV_SECRET, raising=False)
    assert relay.get_relay_secret() is None
    monkeypatch.setenv(relay.ENV_SECRET, "short")
    assert relay.get_relay_secret() is None
    monkeypatch.setenv(relay.ENV_SECRET, SECRET)
    assert relay.get_relay_secret() == SECRET


def test_parse_compliance_change_envelope():
    """The policy-signal envelope flattens into the documented columns."""
    parsed = relay.parse_config_event(COMPLIANCE_ENVELOPE)
    assert parsed["event_source"] == "aws.config"
    assert parsed["detail_type"] == "Config Rules Compliance Change"
    assert parsed["message_type"] == "ComplianceChangeNotification"
    assert parsed["config_rule_name"] == "encrypted-volumes"
    assert parsed["resource_id"] == "vol-0didactic123456789"
    assert parsed["resource_type"] == "AWS::EC2::Volume"
    assert parsed["compliance_type"] == "NON_COMPLIANT"
    assert parsed["aws_account"] == "123456789012"
    assert parsed["aws_region"] == "us-east-1"


def test_parse_configuration_item_envelope_prefers_nested_block():
    """The drift-signal envelope nests its facts under detail.configurationItem."""
    parsed = relay.parse_config_event(CONFIG_ITEM_ENVELOPE)
    assert parsed["detail_type"] == "Config Configuration Item Change"
    assert parsed["message_type"] == "ConfigurationItemChangeNotification"
    assert parsed["resource_id"] == "b-iacgenie1234567890"
    assert parsed["resource_type"] == "AWS::S3::Bucket"
    assert parsed["aws_region"] == "eu-west-1"
    assert parsed["aws_account"] == "123456789012"


@pytest.mark.parametrize("envelope", [{}, {"detail": None}, {"detail": "junk"}, [], None, "nope"])
def test_parse_never_raises_on_junk(envelope: Any):
    """Anything unintelligible yields an all-None dict, not a traceback."""
    parsed = relay.parse_config_event(envelope)
    assert set(parsed) == set(relay.EVENT_FIELDS)
    assert all(value is None for value in parsed.values())


def test_parse_without_evaluation_result_leaves_compliance_unknown():
    """A missing verdict stays None rather than masquerading as COMPLIANT."""
    envelope = json.loads(json.dumps(COMPLIANCE_ENVELOPE))
    del envelope["detail"]["newEvaluationResult"]
    parsed = relay.parse_config_event(envelope)
    assert parsed["compliance_type"] is None
    assert parsed["config_rule_name"] == "encrypted-volumes"


def test_containers_are_not_stringified_into_flat_columns():
    """A dict/list value must not become a repr fragment in a VARCHAR column."""
    envelope = {"detail": {"resourceId": {"oops": True}, "configRuleName": "kept"}}
    parsed = relay.parse_config_event(envelope)
    assert parsed["resource_id"] is None
    assert parsed["config_rule_name"] == "kept"


# ---------------------------------------------------------------------------
# B. Router behaviour over HTTP
# ---------------------------------------------------------------------------


def test_valid_signed_post_is_accepted_and_inserted_once():
    """200 + exactly one INSERT carrying all fifteen columns."""
    adapter = FakeAdapter()
    client = _client(adapter)
    body = _body(COMPLIANCE_ENVELOPE)

    response = client.post(WEBHOOK_PATH, content=body, headers=_signed_headers(body))

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    assert payload["duplicate"] is False
    assert payload["detail_type"] == "Config Rules Compliance Change"
    assert payload["resource_id"] == "vol-0didactic123456789"
    assert payload["fingerprint"] == hashlib.sha256(body).hexdigest()
    assert len(payload["fingerprint"]) == 64

    inserts = [sql for sql in adapter.statements if sql.startswith("INSERT INTO aws_config_events")]
    assert len(inserts) == 1, adapter.statements
    columns = inserts[0].split("(", 1)[1].split(")", 1)[0]
    assert {name.strip() for name in columns.split(",")} == EXPECTED_COLUMNS

    stored = adapter.params[-1]
    assert stored["fingerprint"] == hashlib.sha256(body).hexdigest()
    assert stored["signature_scheme"] == "hmac-sha256"
    assert stored["compliance_type"] == "NON_COMPLIANT"
    assert stored["payload_json"] == body.decode("utf-8")
    assert isinstance(stored["received_at"], datetime)


def test_optional_project_id_attributes_the_event():
    """``?project_id=`` rides along; blanks are treated as absent."""
    adapter = FakeAdapter()
    client = _client(adapter)
    body = _body(CONFIG_ITEM_ENVELOPE)

    response = client.post(
        f"{WEBHOOK_PATH}?project_id=proj-42", content=body, headers=_signed_headers(body)
    )
    assert response.status_code == 200, response.text
    assert response.json()["project_id"] == "proj-42"
    assert adapter.params[-1]["project_id"] == "proj-42"

    blank = client.post(f"{WEBHOOK_PATH}?project_id=%20%20", content=body, headers=_signed_headers(body))
    assert blank.status_code == 200
    assert blank.json()["project_id"] is None


def test_unsigned_post_is_rejected_before_anything_else_happens():
    """Missing headers => 401 MISSING_SIGNATURE_HEADERS and zero writes."""
    adapter = FakeAdapter()
    client = _client(adapter)
    response = client.post(WEBHOOK_PATH, json=COMPLIANCE_ENVELOPE)
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "MISSING_SIGNATURE_HEADERS"
    assert adapter.statements == []


def test_forged_signature_is_rejected():
    """Well-formed but wrong digest => 401 SIGNATURE_MISMATCH with advice."""
    adapter = FakeAdapter()
    client = _client(adapter)
    body = _body(COMPLIANCE_ENVELOPE)
    headers = _signed_headers(body, secret="attacker-controlled-secret!!")
    response = client.post(WEBHOOK_PATH, content=body, headers=headers)
    assert response.status_code == 401
    detail = response.json()["detail"]
    assert detail["code"] == "SIGNATURE_MISMATCH"
    assert detail["error"] == "SIGNATURE_MISMATCH"
    assert relay.HEADER_SIGNATURE in detail["message"]
    assert adapter.statements == []


def test_stale_but_well_formed_signature_is_rejected():
    """Clock-skew protection fires even when the digest is perfect."""
    adapter = FakeAdapter()
    client = _client(adapter)
    body = _body(COMPLIANCE_ENVELOPE)
    stale = str(int(time.time()) - 4000)
    response = client.post(WEBHOOK_PATH, content=body, headers=_signed_headers(body, timestamp=stale))
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "TIMESTAMP_OUT_OF_WINDOW"


def test_unset_secret_answers_503_even_for_perfect_requests(monkeypatch: pytest.MonkeyPatch):
    """An unarmed relay refuses everything rather than accepting unsigned mail."""
    monkeypatch.delenv(relay.ENV_SECRET)
    adapter = FakeAdapter()
    client = _client(adapter)
    body = _body(COMPLIANCE_ENVELOPE)
    response = client.post(WEBHOOK_PATH, content=body, headers=_signed_headers(body))
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["code"] == "RELAY_NOT_CONFIGURED"
    assert relay.ENV_SECRET in detail["message"]
    assert adapter.statements == []


def test_non_json_body_under_a_valid_signature_is_invalid_envelope():
    """Garbage that IS authentically ours is a 400 - retrying will not help."""
    adapter = FakeAdapter()
    client = _client(adapter)
    raw = b"not-json"
    response = client.post(WEBHOOK_PATH, content=raw, headers=_signed_headers(raw))
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "INVALID_ENVELOPE"
    assert adapter.statements == []


def test_redelivery_is_collapsed_without_a_second_insert():
    """Known fingerprint => 200 duplicate:true and ZERO inserts."""
    body = _body(COMPLIANCE_ENVELOPE)
    fingerprint = hashlib.sha256(body).hexdigest()
    adapter = FakeAdapter(fingerprints=[fingerprint])
    client = _client(adapter)

    response = client.post(WEBHOOK_PATH, content=body, headers=_signed_headers(body))

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    assert payload["duplicate"] is True
    assert payload["event_row_id"] is None
    assert not [sql for sql in adapter.statements if sql.startswith("INSERT")]


def test_unique_race_loss_is_reported_as_duplicate():
    """Losing the race to a concurrent redelivery is benign, not a 503."""
    adapter = FakeAdapter(fail_insert="psycopg.errors.UniqueViolation: duplicate key value violates unique constraint")
    client = _client(adapter)
    body = _body(COMPLIANCE_ENVELOPE)
    response = client.post(WEBHOOK_PATH, content=body, headers=_signed_headers(body))
    assert response.status_code == 200, response.text
    assert response.json()["duplicate"] is True


def test_genuine_write_failure_answers_503_so_eventbridge_retries():
    """Any other storage fault must NOT be laundered into a 200."""
    adapter = FakeAdapter(fail_insert="psycopg.OperationalError: connection reset by peer")
    client = _client(adapter)
    body = _body(COMPLIANCE_ENVELOPE)
    response = client.post(WEBHOOK_PATH, content=body, headers=_signed_headers(body))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "STORAGE_UNAVAILABLE"


def test_missing_adapter_answers_503_storage_unavailable():
    """No database => honest 503; EventBridge keeps the delivery pending."""
    client = _client(None)
    body = _body(COMPLIANCE_ENVELOPE)
    response = client.post(WEBHOOK_PATH, content=body, headers=_signed_headers(body))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "STORAGE_UNAVAILABLE"


def test_status_surface_requires_owner_or_admin():
    """Owner sees the tile; a viewer is refused with ROLE_FORBIDDEN."""
    adapter = FakeAdapter()
    body = _body(COMPLIANCE_ENVELOPE)
    _client(adapter).post(WEBHOOK_PATH, content=body, headers=_signed_headers(body))

    owner = _client(adapter, OWNER).get(STATUS_PATH)
    assert owner.status_code == 200, owner.text
    payload = owner.json()
    assert payload["configured"] is True
    assert payload["total_events"] == 1
    assert payload["distinct_resources"] == 1
    assert payload["last_event_at"]
    assert payload["template_endpoint"] == TEMPLATE_PATH
    assert payload["docs_path"] == "platform/docs/AWS_CONFIG_RELAY.md"
    assert payload["replay_window_seconds"] == relay.REPLAY_WINDOW_SECONDS

    admin = _client(adapter, ADMIN).get(STATUS_PATH)
    assert admin.status_code == 200

    viewer = _client(adapter, VIEWER).get(STATUS_PATH)
    assert viewer.status_code == 403
    assert viewer.json()["detail"]["code"] == "ROLE_FORBIDDEN"


def test_status_counters_degrade_to_none_when_the_ledger_is_unreadable():
    """Unknown is reported as null; ``configured`` stays truthful regardless."""
    adapter = FakeAdapter(explode_reads=True)
    response = _client(adapter, OWNER).get(STATUS_PATH)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["configured"] is True
    assert payload["total_events"] is None
    assert payload["distinct_resources"] is None
    assert payload["last_event_at"] is None


def test_template_downloads_as_an_attachment_for_managers_only():
    """Owners get the YAML as a file download; viewers get 403."""
    response = _client(FakeAdapter(), OWNER).get(TEMPLATE_PATH)
    assert response.status_code == 200, response.text
    assert "AWS::Config::ConfigurationRecorder" in response.text
    disposition = response.headers.get("content-disposition", "")
    assert disposition.startswith("attachment")
    assert "iacgenie-aws-config-relay.yaml" in disposition
    assert response.headers.get("content-type", "").startswith("application/x-yaml")

    viewer = _client(FakeAdapter(), VIEWER).get(TEMPLATE_PATH)
    assert viewer.status_code == 403


def test_ingestion_route_has_no_jwt_dependency():
    """Structural guard: forgetting the signature check must not be masked by auth.

    The route is mounted WITHOUT ``verify_access_token`` - asserted here so a
    future refactor that bolts a session dependency onto a machine-to-machine
    endpoint (breaking every customer relay) fails a test rather than production.
    """
    route = next(r for r in webhooks.router.routes if r.path == WEBHOOK_PATH)

    def _calls(dependant: Any):
        yield dependant.call
        for child in getattr(dependant, "dependencies", ()) or ():
            yield from _calls(child)

    assert verify_access_token not in set(_calls(route.dependant))

    status_route = next(r for r in webhooks.router.routes if r.path == STATUS_PATH)
    assert verify_access_token in set(_calls(status_route.dependant))


def test_lambda_handler_signature_verifies_with_the_platform_verifier(
    monkeypatch: pytest.MonkeyPatch,
):
    """Cross-language handshake: the CUSTOMER-side Lambda and the platform agree.

    The forwarder recomputes the HMAC inline (it cannot import platform code), so
    this test loads it, stubs ``boto3`` and ``urlopen``, captures the outgoing
    request and hands it to the REAL verifier. Without this, a change to either
    side's signing recipe would only surface in a customer's CloudWatch logs.
    """
    import types

    forwarder = _load_module("iacgenie_lambda_forwarder", HANDLER_PATH)

    class _StubSsm:
        def get_parameter(self, Name: str, WithDecryption: bool = True):
            assert Name == "/iacgenie/webhook-secret"
            return {"Parameter": {"Value": SECRET}}

    stub_boto = types.SimpleNamespace(client=lambda _service: _StubSsm())
    monkeypatch.setitem(sys.modules, "boto3", stub_boto)
    monkeypatch.setenv("WEBHOOK_URL", "https://platform.example.com" + WEBHOOK_PATH)
    monkeypatch.setenv("SECRET_PARAMETER_NAME", "/iacgenie/webhook-secret")
    monkeypatch.setattr(forwarder, "_SECRET_CACHE", {"secret": None, "fetched_at": 0.0})

    captured: Dict[str, Any] = {}

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _Response()

    monkeypatch.setattr(forwarder, "urlopen", _fake_urlopen)

    result = forwarder.handler(CONFIG_ITEM_ENVELOPE, None)

    assert result == {"statusCode": 200}
    request = captured["request"]
    assert captured["timeout"] == forwarder.REQUEST_TIMEOUT_SECONDS

    headers = dict(request.header_items())
    lowered = {key.lower(): value for key, value in headers.items()}
    assert lowered[relay.HEADER_TIMESTAMP.lower()].isdigit()
    assert lowered[relay.HEADER_SIGNATURE.lower()].startswith(relay.SIGNATURE_PREFIX)

    # The decisive assertion: bytes on the wire verify under the platform secret.
    relay.verify_webhook_request(
        raw_body=request.data, headers=headers, secret=SECRET
    )
    assert json.loads(request.data.decode("utf-8"))["detail-type"] == (
        "Config Configuration Item Change"
    )


def test_lambda_handler_raises_rather_than_swallowing_failures(
    monkeypatch: pytest.MonkeyPatch,
):
    """Non-2xx and plaintext URLs must FAIL LOUDLY so EventBridge retries."""
    import urllib.error

    forwarder = _load_module("iacgenie_lambda_forwarder_errors", HANDLER_PATH)
    monkeypatch.setattr(forwarder, "_SECRET_CACHE", {"secret": SECRET, "fetched_at": time.time()})

    def _boom(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 503, "Service Unavailable", {}, None  # type: ignore[arg-type]
        )

    monkeypatch.setattr(forwarder, "urlopen", _boom)
    monkeypatch.setenv("WEBHOOK_URL", "https://platform.example.com" + WEBHOOK_PATH)
    monkeypatch.setenv("SECRET_PARAMETER_NAME", "/iacgenie/webhook-secret")
    with pytest.raises(urllib.error.HTTPError):
        forwarder.handler(CONFIG_ITEM_ENVELOPE, None)

    # A plaintext destination is refused before any secret is touched: signing in
    # the clear would hand the signature basis to an on-path attacker.
    monkeypatch.setenv("WEBHOOK_URL", "http://platform.example.com" + WEBHOOK_PATH)
    with pytest.raises(RuntimeError):
        forwarder.handler(CONFIG_ITEM_ENVELOPE, None)


# ---------------------------------------------------------------------------
# C. Artifact integrity (migration, template, embedded blob, docs)
# ---------------------------------------------------------------------------


def _declared_revisions() -> Dict[str, Optional[str]]:
    """Map every migration's ``revision`` literal to its ``down_revision``.

    Parsed with :mod:`ast` rather than regexes: quoted assignment values are
    exactly what a scanner gets wrong, and a wrong answer here would hide a broken
    chain instead of reporting it.
    """
    import ast

    chain: Dict[str, Optional[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.name)
        revision = parent = None
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target = node.targets[0]
            if not isinstance(target, ast.Name) or target.id not in {"revision", "down_revision"}:
                continue
            value = node.value
            literal = value.value if isinstance(value, ast.Constant) else None
            if target.id == "revision":
                revision = literal
            else:
                parent = literal
        if revision:
            chain[str(revision)] = str(parent) if parent else None
    return chain


def test_ledger_migration_exists_and_is_chained_into_one_history():
    """Contract: one ledger migration, numbered consistently, linked to its parent.

    Numbering is arbitrated at commit time, so this asserts the INVARIANTS that
    matter - the file exists, its revision matches its filename prefix, and its
    parent is another real revision - instead of hard-coded digits.
    """
    matches = sorted(MIGRATIONS_DIR.glob(MIGRATION_GLOB))
    assert len(matches) == 1, f"expected exactly one ledger migration, got {[m.name for m in matches]}"
    path = matches[0]
    text = path.read_text(encoding="utf-8")

    chain = _declared_revisions()
    declared = sorted(
        (rev for rev in chain if rev in path.stem),
        key=len,
        reverse=True,
    )
    revision = declared[0] if declared else None
    assert revision is not None, f"{path.name} declares no revision literal"
    assert path.stem.startswith(revision), (
        f"{path.name} declares revision {revision!r}; the stem should agree"
    )
    parent = chain[revision]
    assert parent is not None, "ledger migration must chain onto a predecessor"
    assert parent in chain, f"ledger migration points at unknown parent {parent!r}"

    # The SQL contract, independent of the number.
    assert "CREATE TABLE IF NOT EXISTS aws_config_events" in text
    assert "CREATE UNIQUE INDEX IF NOT EXISTS ux_aws_config_events_fingerprint" in text
    assert "ix_aws_config_events_project_received" in text
    assert "ix_aws_config_events_resource" in text
    assert "DROP TABLE IF EXISTS aws_config_events" in text
    # The deliberate inversion of the house CHECK habit must stay EXPLAINED.
    assert "CHECK" in text
    # Every column the service writes has to exist in the DDL.
    for column in EXPECTED_COLUMNS:
        assert column in text, f"column {column} missing from the migration"


def test_cfn_template_contains_the_expected_shape():
    """The customer-facing artefact advertises every moving part."""
    text = CFN_TEMPLATE_PATH.read_text(encoding="utf-8")
    for needle in (
        "AWS::Config::ConfigurationRecorder",
        "AWS::Events::Rule",
        "AWS::Lambda::Function",
        "AWS::Lambda::Permission",
        "Config Configuration Item Change",
        "Config Rules Compliance Change",
        "WebhookUrl",
        "WebhookSecretParameterName",
        "AWS_ConfigRole",
        "SampleRulesEnabled",
    ):
        assert needle in text, needle


def test_embedded_zip_matches_the_handler_source_byte_for_byte():
    """The blob in the template IS templates/cfn/lambda_forwarder.py."""
    lines = CFN_TEMPLATE_PATH.read_text(encoding="utf-8").split("\n")
    start = next(i for i, line in enumerate(lines) if line.strip() == "Content: |-")
    indent = len(lines[start]) - len(lines[start].lstrip())
    block: List[str] = []
    for line in lines[start + 1:]:
        if line.strip() and (len(line) - len(line.lstrip())) <= indent:
            break
        block.append(line.strip())
    assert block, "template carries no embedded blob"

    decoded = base64.b64decode("".join(block))
    archive = zipfile.ZipFile(io.BytesIO(decoded))
    assert archive.namelist() == ["lambda_function.py"]
    source = archive.read("lambda_function.py").decode("utf-8")
    assert source == HANDLER_PATH.read_text(encoding="utf-8")
    compiled = compile(source, "lambda_forwarder.py", "exec")
    assert compiled is not None


def test_regenerating_the_blob_is_idempotent():
    """Splicing twice must not grow the file - the generator's own contract."""
    generator = _load_generator()
    blob = generator.build_blob(HANDLER_PATH.read_text(encoding="utf-8"))
    lines = CFN_TEMPLATE_PATH.read_text(encoding="utf-8").split("\n")
    once = generator.splice(lines, blob)
    twice = generator.splice(once, blob)
    assert once == twice
    assert sum(1 for line in once if line.strip() == generator.BANNER) == 1


def test_operator_docs_exist_and_state_the_pull_default():
    """The docs are part of the deliverable; the product stance must be visible."""
    text = DOC_PATH.read_text(encoding="utf-8")
    assert "polling" in text.lower()
    assert "openssl rand -hex 32" in text
    assert "AWS_CONFIG_WEBHOOK_SECRET" in text
    assert "send_test_aws_config_event.py" in text


def test_deep_yaml_structure_when_pyyaml_happens_to_be_installed():
    """Skipped (never failed) where PyYAML is absent - it is not a dependency."""
    yaml = pytest.importorskip("yaml")

    class TolerantLoader(yaml.SafeLoader):
        """SafeLoader extended to tolerate CloudFormation intrinsic-function tags."""

    def _capture(loader: Any, suffix: str, node: Any) -> Any:
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node, deep=True)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node, deep=True)
        return loader.construct_scalar(node)

    TolerantLoader.add_multi_constructor("!", _capture)

    document = yaml.load(CFN_TEMPLATE_PATH.read_text(encoding="utf-8"), TolerantLoader)
    resources = document["Resources"]
    assert len(resources) >= 8
    types = {resource.get("Type") for resource in resources.values()}
    assert "AWS::Config::ConfigurationRecorder" in types
    assert "AWS::Events::Rule" in types
    rule = resources["ConfigChangeRule"]["Properties"]["EventPattern"]
    assert rule["source"] == ["aws.config"]
    assert set(rule["detail-type"]) == {
        "Config Configuration Item Change",
        "Config Rules Compliance Change",
    }
    conditioned = [
        name
        for name, resource in resources.items()
        if resource.get("Type") == "AWS::Config::ConfigRule"
    ]
    assert len(conditioned) == 4
    assert all(resources[name]["Condition"] == "SampleRulesEnabled" for name in conditioned)
