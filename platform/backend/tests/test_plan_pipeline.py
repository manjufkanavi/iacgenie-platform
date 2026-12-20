# SPDX-License-Identifier: MPL-2.0
"""VFY-2.2 unit tests for services/plan_pipeline.py.

Pure-parser tests need no collaborators at all; the persistence tests drive
:func:`persist_plan` against recording doubles for the MinIO persister and the
``tofu_artifacts`` repository, so nothing external is contacted.

Fixtures defined HERE are reused by tests/test_plan_gate.py and
tests/test_orchestrator_plan_gate.py (``from tests.test_plan_pipeline import FIXTURE_SHOW``).
"""

import copy
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

from services import plan_pipeline as pp  # noqa: E402
from services.plan_pipeline import (  # noqa: E402
    MAX_STRING_VALUE_CHARS,
    MAX_TRUNCATE_SUFFIX,
    MASK,
    parse_show_json,
    plan_sha256,
)

#: Canonical ``tofu show -json`` document exercising every category + a secret.
FIXTURE_SHOW = {
    "format_version": "1.2",
    "terraform_version": "1.12.5",
    "timestamp": "2026-12-08T12:00:00Z",
    "planned_values": {"root_module": {}},
    "resource_changes": [
        # 1 ADD: aws_s3_bucket.logs
        {
            "address": "aws_s3_bucket.logs",
            "type": "aws_s3_bucket",
            "name": "logs",
            "provider_name": "registry.opentofu.org/hashicorp/aws",
            "mode": "managed",
            "change": {
                "actions": ["add"],
                "before": None,
                "after": {
                    "bucket_prefix": "iacgenie-logs-",
                    "tags": {"Environment": "prod"},
                    "grants": ["x" * 250],
                },
            },
        },
        # 2 ADD: aws_s3_bucket.assets
        {
            "address": "aws_s3_bucket.assets",
            "type": "aws_s3_bucket",
            "name": "assets",
            "provider_name": "registry.opentofu.org/hashicorp/aws",
            "mode": "managed",
            "change": {"actions": ["add"], "before": None, "after": {"bucket": "iacgenie-assets"}},
        },
        # 3 CHANGE: aws_dynamodb_table.users (billing flip + sensitive attr)
        {
            "address": "aws_dynamodb_table.users",
            "type": "aws_dynamodb_table",
            "name": "users",
            "provider_name": "registry.opentofu.org/hashicorp/aws",
            "mode": "managed",
            "change": {
                "actions": ["update"],
                "before": {"billing_mode": "PROVISIONED", "master_password": "hunter2-old"},
                "after": {
                    "billing_mode": "PAY_PER_REQUEST",
                    "master_password": "hunter2-new",
                    "read_capacity": 5,
                },
            },
        },
        # 4 DESTROY: aws_sqs_queue.old
        {
            "address": "aws_sqs_queue.old",
            "type": "aws_sqs_queue",
            "name": "old",
            "provider_name": "registry.opentofu.org/hashicorp/aws",
            "mode": "managed",
            "change": {"actions": ["delete"], "before": {"name": "old-q"}, "after": None},
        },
        # 5 NO-OP: aws_sns_topic.keep
        {
            "address": "aws_sns_topic.keep",
            "type": "aws_sns_topic",
            "name": "keep",
            "provider_name": "registry.opentofu.org/hashicorp/aws",
            "mode": "managed",
            "change": {
                "actions": ["no-op"],
                "before": {"display_name": "keep"},
                "after": {"display_name": "keep"},
            },
        },
    ],
    "output_changes": {},
    "configuration": {"root_module": {}},
}

EXPECTED_SUMMARY = {"add": 2, "change": 1, "destroy": 1, "no_op": 1, "read": 0, "total": 5}


def _entry(address: str) -> dict:
    """Look one resource entry up by address inside the parsed fixture."""
    for item in parse_show_json(FIXTURE_SHOW)["resources"]:
        if item["address"] == address:
            return item
    raise AssertionError(f"fixture has no resource {address!r}")


@pytest.fixture(autouse=True)
def clean_cache():
    """Keep the module-level plan cache pristine around every test."""
    pp.clear_plan_cache()
    yield
    pp.clear_plan_cache()


# ---------------------------------------------------------------------------
# parsing / summaries
# ---------------------------------------------------------------------------


def test_fixture_counts():
    parsed = parse_show_json(FIXTURE_SHOW)
    assert parsed["resource_summary"] == EXPECTED_SUMMARY
    assert parsed["planned_add"] == 2
    assert parsed["planned_change"] == 1
    assert parsed["planned_destroy"] == 1
    assert parsed["resources_truncated"] is False


def test_categories_per_resource():
    parsed = parse_show_json(FIXTURE_SHOW)
    assert [r["category"] for r in parsed["resources"]] == [
        "add",
        "add",
        "change",
        "destroy",
        "noop",
    ]
    assert parsed["resources"][0]["mode"] == "managed"
    assert parsed["resources"][0]["actions"] == ["add"]


def test_attribute_diff_added_removed_updated():
    users = _entry("aws_dynamodb_table.users")["attributes"]
    assert {
        "attribute": "billing_mode",
        "before": "PROVISIONED",
        "after": "PAY_PER_REQUEST",
    } in users["updated"]
    assert "read_capacity" in users["added"]
    assert users["removed"] == []
    assert isinstance(users["unchanged"], int) and users["unchanged"] >= 0

    logs = _entry("aws_s3_bucket.logs")["attributes"]
    assert "bucket_prefix" in logs["added"]
    assert "tags.Environment" in logs["added"]

    queue = _entry("aws_sqs_queue.old")["attributes"]
    assert "name" in queue["removed"]

    keep = _entry("aws_sns_topic.keep")["attributes"]
    assert keep["updated"] == [] and keep["unchanged"] == 1


def test_sensitive_masking():
    users = _entry("aws_dynamodb_table.users")["attributes"]
    hits = [u for u in users["updated"] if u["attribute"].endswith("master_password")]
    assert len(hits) == 1
    assert hits[0]["before"] == MASK
    assert hits[0]["after"] == MASK
    assert "hunter2" not in json.dumps(parse_show_json(FIXTURE_SHOW))


def test_long_string_truncation():
    raw_grants = FIXTURE_SHOW["resource_changes"][0]["change"]["after"]["grants"]
    rendered = pp._render_scalar(raw_grants)
    assert rendered is not None
    assert len(rendered) <= MAX_STRING_VALUE_CHARS + len(MAX_TRUNCATE_SUFFIX)
    assert rendered.endswith(MAX_TRUNCATE_SUFFIX)
    # Flattening keeps long leaves intact so the renderer is the only place cutting.
    flat = pp._flatten(FIXTURE_SHOW["resource_changes"][0]["change"]["after"])
    assert flat["grants"] == raw_grants


def test_sha_stable_across_timestamps():
    moved = copy.deepcopy(FIXTURE_SHOW)
    moved["timestamp"] = "2031-01-01T00:00:00Z"
    assert plan_sha256(moved) == plan_sha256(FIXTURE_SHOW)

    changed = copy.deepcopy(FIXTURE_SHOW)
    changed["resource_changes"][1]["change"]["after"]["bucket"] = "iacgenie-other"
    assert plan_sha256(changed) != plan_sha256(FIXTURE_SHOW)


def test_sha_stable_across_relevant_attributes_ordering():
    """R1: Go-map iteration order must not churn the sha across no-op re-plans."""
    base = copy.deepcopy(FIXTURE_SHOW)
    base["relevant_attributes"] = [
        {"attribute": ["id", "arn"], "resource": "aws_s3_bucket.logs"},
        {"attribute": ["bucket", "region"], "resource": "aws_s3_bucket.assets"},
    ]
    reordered = copy.deepcopy(base)
    # Outer list shuffled AND one entry's inner attribute list flipped -- both
    # are pure Go-map-iteration artifacts of a re-plan of identical code.
    reordered["relevant_attributes"] = [
        {"attribute": ["region", "bucket"], "resource": "aws_s3_bucket.assets"},
        {"attribute": ["arn", "id"], "resource": "aws_s3_bucket.logs"},
    ]
    assert plan_sha256(reordered) == plan_sha256(base)


def test_sha_sensitive_to_resource_changes_with_relevant_attributes_present():
    """The canonicalization must stay scoped: real resource diffs still change the sha."""
    base = copy.deepcopy(FIXTURE_SHOW)
    base["relevant_attributes"] = [
        {"attribute": ["id", "arn"], "resource": "aws_s3_bucket.logs"},
    ]
    changed = copy.deepcopy(base)
    changed["resource_changes"][0]["change"]["after"]["bucket_prefix"] = "iacgenie-other-"
    assert plan_sha256(changed) != plan_sha256(base)

    # And list order inside resource_changes is semantic -- swapping entries
    # must NOT hash identically (no over-eager sorting anywhere).
    swapped = copy.deepcopy(base)
    swapped["resource_changes"] = list(reversed(swapped["resource_changes"]))
    assert plan_sha256(swapped) != plan_sha256(base)


def test_parse_rejects_non_dict():
    with pytest.raises(ValueError):
        parse_show_json("nope")
    with pytest.raises(ValueError):
        parse_show_json(None)


# ---------------------------------------------------------------------------
# persistence (double-driven)
# ---------------------------------------------------------------------------


class FakePersister:
    """Records upload_artifact calls; mimics the real storage_path layout."""

    def __init__(self, boom=False):
        self.uploads = []
        self.boom = boom

    async def upload_artifact(self, **kwargs):
        if self.boom:
            raise RuntimeError("minio unreachable")
        self.uploads.append(kwargs)
        return {
            "storage_path": f"artifacts/sessions/{kwargs['session_id']}"
            f"/iter_{kwargs['iteration_num']}/{kwargs['filename']}",
            "url": "https://minio.invalid/x",
            "artifact_id": "art-1",
            "expires_at": None,
        }


class FakeRepo:
    """Records artifact registrations for the plan pipeline."""

    def __init__(self):
        self.artifacts = []
        self.finished = []

    def create_run(self, **kwargs):
        return {"id": "run-1", "created_at": "2026-12-08T12:00:00"}

    def finish_run(self, run_id, **kwargs):
        self.finished.append((run_id, kwargs))
        return True

    def latest_run(self, session_id, stage, status="success"):
        return None

    def add_artifact(self, run_id, kind, minio_key, size=None, sha256=None):
        self.artifacts.append(
            {
                "run_id": run_id,
                "kind": kind,
                "minio_key": minio_key,
                "size": size,
                "sha256": sha256,
            }
        )
        return {"id": f"artifact-{len(self.artifacts)}"}

    def list_artifacts(self, run_id):
        return []


class RecordingBroadcaster:
    def __init__(self):
        self.events = []

    def broadcast_plan_ready(self, session_id, resource_summary, **extra):
        self.events.append(
            {"session_id": session_id, "resource_summary": resource_summary, **extra}
        )
        return 1


def _install(monkeypatch, persister, repo):
    """Point the LAZY IMPORT SOURCES at the doubles."""
    import modules.artifact_store.artifact_persister as ap_mod
    import repositories.tofu_repository as tr_mod

    monkeypatch.setattr(ap_mod, "artifact_persister", persister)
    monkeypatch.setattr(tr_mod, "get_tofu_repository", lambda: repo)


async def test_persist_plan_writes_artifacts_and_broadcasts(tmp_path, monkeypatch):
    tfplan = tmp_path / "tfplan"
    tfplan.write_bytes(b"\x00fake-tfplan")

    persister = FakePersister()
    repo = FakeRepo()
    broadcaster = RecordingBroadcaster()
    _install(monkeypatch, persister, repo)

    descriptor = await pp.persist_plan(
        "sess-plan", FIXTURE_SHOW, tfplan, "run-1", iteration=1, broadcaster=broadcaster
    )

    expected_sha = plan_sha256(FIXTURE_SHOW)
    assert descriptor["plan_sha256"] == expected_sha
    assert descriptor["resource_summary"] == EXPECTED_SUMMARY
    assert descriptor["run_id"] == "run-1"

    # --- MinIO uploads: one JSON plan + one binary tfplan --------------------
    by_type = {u["artifact_type"]: u for u in persister.uploads}
    assert set(by_type) == {"plan", "output"}
    assert json.loads(by_type["plan"]["content"]) == FIXTURE_SHOW
    assert by_type["plan"]["content_type"] == "application/json"
    assert by_type["output"]["content"] == b"\x00fake-tfplan"
    assert by_type["output"]["content_type"] == "application/octet-stream"

    # --- tofu_artifacts rows -------------------------------------------------
    kinds = {row["kind"] for row in repo.artifacts}
    assert kinds == {"plan", "tfplan"}
    plan_row = next(r for r in repo.artifacts if r["kind"] == "plan")
    tfplan_row = next(r for r in repo.artifacts if r["kind"] == "tfplan")
    assert plan_row["sha256"] == descriptor["plan_sha256"]
    assert plan_row["size"] == len(json.dumps(FIXTURE_SHOW, indent=2, sort_keys=True).encode())
    assert tfplan_row["sha256"] == hashlib.sha256(b"\x00fake-tfplan").hexdigest()
    assert tfplan_row["size"] == len(b"\x00fake-tfplan")
    assert plan_row["run_id"] == "run-1" and tfplan_row["run_id"] == "run-1"

    # --- cache + broadcast ---------------------------------------------------
    cached = pp.get_cached_plan("sess-plan")
    assert cached["parsed"]["resource_summary"]["add"] == 2
    assert cached["sha256"] == expected_sha
    assert broadcaster.events and broadcaster.events[0]["resource_summary"]["add"] == 2
    assert broadcaster.events[0]["plan_sha256"] == expected_sha


async def test_persist_plan_never_raises(tmp_path, monkeypatch):
    tfplan = tmp_path / "tfplan"
    tfplan.write_bytes(b"\x00fake-tfplan")
    _install(monkeypatch, FakePersister(boom=True), FakeRepo())

    descriptor = await pp.persist_plan(
        "sess-boom", FIXTURE_SHOW, tfplan, "run-1", iteration=1, broadcaster=None
    )
    # Either an empty descriptor or one with Nones — but never an exception.
    assert descriptor == {} or descriptor["plan_minio_key"] is None
    assert descriptor.get("tfplan_minio_key") is None


async def test_persist_plan_for_session_without_show_support():
    runner = SimpleNamespace(workspace_root="/tmp/whatever")
    assert await pp.persist_plan_for_session("sess-noshow", runner) == {}


def test_create_vocabulary_counted_as_add():
    """Regression (found live on OpenTofu 1.12.5): modern tofu emits the
    action verb ``create`` where legacy Terraform emitted ``add``. Both
    spellings must count as additions, otherwise every fresh plan reports
    add=0 and the review summary lies."""
    show = copy.deepcopy(FIXTURE_SHOW)
    for rc in show["resource_changes"]:
        rc["change"]["actions"] = [
            "create" if a == "add" else a for a in rc["change"]["actions"]
        ]
    parsed = pp.parse_show_json(show)
    assert parsed["resource_summary"]["add"] == 2
    assert parsed["resource_summary"]["total"] == 5
    assert parsed["planned_add"] == 2
    assert parsed["resources"][0]["category"] == "add"
    assert parsed["resources"][0]["actions"] == ["create"]
