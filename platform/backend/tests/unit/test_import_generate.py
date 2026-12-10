# SPDX-License-Identifier: MPL-2.0
"""F6.3 generate-config-out loop + residual-diff classifier tests.

NO docker, NO tofu, NO DB, NO broker. Doubling strategy cloned from
``tests/unit/test_import_api.py`` (F6.1): a STRICT fake adapter that
recognises every statement the service AND the router issue by a distinctive
substring (anything else raises AssertionError — a query that grows without
being taught here must fail loudly), and a fake ``loop_runner`` seam that
materialises canned ``iacgenie-scan-converge`` outputs into a tmp report dir
exactly like the F6.2 script would.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_import_generate.py -q
"""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.import_generate as gen_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import import_generate as svc  # noqa: E402
from services.import_generate import (  # noqa: E402
    GenerateError,
    LoopOutcome,
    SessionNotReady,
)

MIGRATION_FILE = BACKEND_ROOT / "migrations" / "versions" / "033_import_artifacts.py"

OWNER = {"uid": "uid-owner", "email": "owner@example.com"}
MEMBER = {"uid": "uid-member", "email": "member@example.com"}

SESSION_ID = "sess-1"
PROJECT = "proj-1"
REGION = "us-east-1"


# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------

SAMPLE_ITEMS: List[Dict[str, Any]] = [
    {
        "id": "inv-1",
        "session_id": SESSION_ID,
        "service": "ec2",
        "resource_type": "aws_instance",
        "cloud_id": "i-0abc123",
        "name": "web-1",
        "arn": "arn:aws:ec2:us-east-1:123456789012:instance/i-0abc123",
        "region": REGION,
        "tags_json": {"Name": "web-1"},
        "selected": True,
    },
    {
        "id": "inv-2",
        "session_id": SESSION_ID,
        "service": "s3",
        "resource_type": "aws_s3_bucket",
        "cloud_id": 'my"weird\\bucket',
        "name": None,
        "arn": "arn:aws:s3:::my\"weird\\bucket",
        "region": REGION,
        "tags_json": {},
        "selected": True,
    },
    {
        "id": "inv-3",
        "session_id": SESSION_ID,
        "service": "iam",
        "resource_type": "aws_iam_role",
        "cloud_id": "role-web",
        "name": "web-role",
        "arn": "arn:aws:iam::123456789012:role/web-role",
        "region": "global",
        "tags_json": {},
        "selected": True,
    },
]


def _converged_report() -> Dict[str, Any]:
    return {
        "tool": "iacgenie-scan-converge",
        "task": "F6.2",
        "status": "converged",
        "generated_at": "2026-12-10T00:00:00Z",
        "max_iterations": 5,
        "iterations_used": 2,
        "residual_count": 0,
        "iterations": [{"iteration": 1, "total_resource_changes": 3, "non_no_op": 3},
                       {"iteration": 2, "total_resource_changes": 0, "non_no_op": 0}],
        "residuals": [],
    }


def _residual_report() -> Dict[str, Any]:
    residuals = [
        # stale first sighting of the ec2 address (append-order ledger: the
        # LATER line for one address is the fresher truth)
        {"iteration": 1, "address": "aws_instance.imp_i_0abc123", "type": "aws_instance",
         "name": "imp_i_0abc123", "actions": ["create"], "mode": "managed"},
        {"iteration": 1, "address": "aws_instance.imp_i_0abc123", "type": "aws_instance",
         "name": "imp_i_0abc123", "actions": ["update"], "mode": "managed"},
        {"iteration": 1, "address": "aws_iam_role.imp_role_web", "type": "aws_iam_role",
         "name": "imp_role_web", "actions": ["update"], "mode": "managed"},
        {"iteration": 2, "address": "aws_s3_bucket.imp_bucket", "type": "aws_s3_bucket",
         "name": "imp_bucket", "actions": ["delete"], "mode": "data"},
    ]
    return {
        "tool": "iacgenie-scan-converge",
        "status": "residual",
        "generated_at": "2026-12-10T00:05:00Z",
        "max_iterations": 5,
        "iterations_used": 5,
        "residual_count": len(residuals),
        "iterations": [{"iteration": i, "total_resource_changes": 2, "non_no_op": 2} for i in range(1, 6)],
        "residuals": residuals,
    }


# ---------------------------------------------------------------------------
# Fake loop runner (stands in for docker + iacgenie-scan-converge)
# ---------------------------------------------------------------------------


class FakeRunner:
    """Writes canned converge outputs into the report dir, like the real script."""

    def __init__(self, *, exit_code: int, report: Optional[Dict[str, Any]], write_files: bool = True):
        self.exit_code = exit_code
        self.report = report
        self.write_files = write_files
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, workspace, report_dir, *, max_iterations, image=None, timeout_seconds=None):
        self.calls.append({
            "workspace": workspace,
            "report_dir": report_dir,
            "max_iterations": max_iterations,
            "image": image,
        })
        report_dir.mkdir(parents=True, exist_ok=True)
        files: Dict[str, bytes] = {}
        if self.write_files and self.report is not None:
            payload = json.dumps(self.report, indent=2).encode("utf-8")
            (report_dir / "report.json").write_bytes(payload)
            files["report.json"] = payload
            residuals = self.report.get("residuals") or []
            ndjson = "".join(json.dumps(r) + "\n" for r in residuals).encode("utf-8")
            (report_dir / "residuals.ndjson").write_bytes(ndjson)
            files["residuals.ndjson"] = ndjson
            md = b"# canned report\n"
            (report_dir / "report.md").write_bytes(md)
            files["report.md"] = md
        return LoopOutcome(
            exit_code=self.exit_code,
            report=self.report,
            stderr_tail="" if self.exit_code != 1 else "boom: engine exploded",
            report_dir=report_dir,
            files=files,
        )


# ---------------------------------------------------------------------------
# STRICT fake adapter
# ---------------------------------------------------------------------------


class FakeAdapter:
    """Recognises every statement the F6.3 family issues; screams about others."""

    def __init__(self, *, session: Optional[Dict[str, Any]] = None,
                 inventory: Optional[List[Dict[str, Any]]] = None,
                 selected_count: int = 3,
                 artifacts: Optional[List[Dict[str, Any]]] = None,
                 role_probe: str = "owner"):
        self.session = session
        self.inventory = inventory if inventory is not None else SAMPLE_ITEMS
        self.selected_count = selected_count
        self.artifacts = artifacts or []
        self.role_probe = role_probe
        self.writes: List[Dict[str, Any]] = []
        self.queries: List[Dict[str, Any]] = []
        self.status_updates: List[str] = []

    # -- adapter verbs ------------------------------------------------------
    async def execute_query(self, sql: str, params: Dict[str, Any]):
        return self._route(sql, params, write=False)

    async def execute_command(self, sql: str, params: Dict[str, Any]):
        return self._route(sql, params, write=True)

    # -- RBAC probes (duck-typed attributes, not SQL) -----------------------
    async def get_project(self, uid: str, project_id: str):
        if self.role_probe == "owner":
            return {"id": project_id}
        return None

    async def list_team_members(self, uid: str, project_id: str):
        if self.role_probe == "member":
            return [{"user_id": "uid-member", "role": "member", "email": "member@example.com"}]
        return []

    # -- routing ------------------------------------------------------------
    def _record_write(self, sql: str, params: Dict[str, Any]) -> None:
        self.writes.append({"sql": sql, "params": dict(params)})
        if "UPDATE import_sessions SET status" in sql:
            self.status_updates.append(str(params.get("status")))

    def _route(self, sql: str, params: Dict[str, Any], *, write: bool):
        if write:
            self._record_write(sql, params)
            return []
        self.queries.append({"sql": sql, "params": dict(params)})

        if "FROM import_sessions WHERE id" in sql:
            return [self.session] if self.session else []
        if "COUNT(*)" in sql and "FROM import_inventory" in sql:
            return [{"cnt": self.selected_count}]
        if "FROM import_inventory" in sql:
            return [dict(row) for row in self.inventory]
        if "FROM import_artifacts" in sql:
            return [dict(row) for row in self.artifacts]
        raise AssertionError(f"FakeAdapter met an untaught statement: {sql!r}")


# ---------------------------------------------------------------------------
# Minimal app for router tests
# ---------------------------------------------------------------------------


def _make_client(adapter: FakeAdapter, user: Dict[str, Any]) -> TestClient:
    app = FastAPI()
    app.include_router(gen_router_mod.router)

    from middleware.auth_middleware import verify_access_token as vat

    async def _override_user():
        return user

    app.dependency_overrides[vat] = _override_user

    async def _override_adapter():
        return adapter

    app.dependency_overrides[gen_router_mod.get_generate_adapter] = _override_adapter
    return TestClient(app)


@pytest.fixture()
def tmp_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "artifacts"
    root.mkdir()
    monkeypatch.setenv("IMPORT_ARTIFACT_ROOT", str(root))
    return root


# ---------------------------------------------------------------------------
# Pure rendering
# ---------------------------------------------------------------------------


class TestRendering:
    def test_providers_tf_has_region_and_floor(self):
        text = svc.render_providers_tf(REGION)
        assert 'region = "us-east-1"' in text
        assert '>= 1.5.0' in text
        assert "hashicorp/aws" in text

    def test_providers_tf_sanitizes_hostile_region(self):
        text = svc.render_providers_tf('us"; DROP TABLE x')
        # the literal interpolation must not contain quote-breaking junk
        line = [l for l in text.splitlines() if l.strip().startswith("region")][0]
        assert line.count('"') == 2

    def test_import_blocks_one_per_item_sorted_and_escaped(self):
        text = svc.render_import_blocks(SAMPLE_ITEMS)
        assert text.count("import {") == 3
        # deterministic sort: ec2 < iam < s3
        positions = [text.index(t) for t in ("aws_instance", "aws_iam_role", "aws_s3_bucket")]
        assert positions == sorted(positions)
        # hostile bucket name escaped inside the HCL string literal
        assert 'my\\"weird\\\\bucket' in text
        assert "web-1" in text  # discovered-name comment

    def test_import_blocks_dedupe_and_skip_incomplete(self):
        dup = [dict(SAMPLE_ITEMS[0]), dict(SAMPLE_ITEMS[0])]
        broken = [{"service": "ec2", "resource_type": "", "cloud_id": "x"}]
        text = svc.render_import_blocks(dup + broken)
        assert text.count("import {") == 1
        assert "(no importable resources were selected)" not in text

    def test_import_blocks_empty_selection_notice(self):
        text = svc.render_import_blocks([])
        assert "(no importable resources were selected)" in text


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------


class TestClassifier:
    def test_summarize_latest_occurrence_per_address(self):
        residuals = _residual_report()["residuals"]
        summary = svc.summarize_actions(residuals)
        # ec2 appears twice (iter1 create, iter1 update) -> counted once as update
        # iam update -> update; s3 delete -> destroy
        assert summary == {"create": 0, "update": 2, "destroy": 1}

    def test_classify_destroy_beats_everything(self):
        entry = {"address": "a.b", "type": "aws_iam_role", "actions": ["delete"]}
        out = svc.classify_residual(entry)
        assert out["category"] == svc.CATEGORY_DESTROY_RISK
        assert out["severity"] == "critical"

    def test_classify_iam_rough_edge(self):
        entry = {"address": "a.b", "type": "aws_iam_policy", "actions": ["update"]}
        out = svc.classify_residual(entry)
        assert out["category"] == svc.CATEGORY_IAM_ROUGH_EDGE
        assert out["severity"] == "high"

    def test_classify_computed_noise_needs_excerpt(self):
        entry = {"address": "a.b", "type": "aws_s3_bucket", "actions": ["update"]}
        change = {"before": {"tags_all": {"x": "1"}, "arn": "old"},
                  "after": {"tags_all": {"x": "1", "y": "2"}, "arn": "new"}}
        out = svc.classify_residual(entry, change=change)
        assert out["category"] == svc.CATEGORY_COMPUTED_NOISE
        assert out["differingAttributes"] == ["arn", "tags_all"]

    def test_classify_attribute_gap_when_concrete_diff(self):
        entry = {"address": "a.b", "type": "aws_instance", "actions": ["update"]}
        change = {"before": {"instance_type": "t3.micro"}, "after": {"instance_type": "t3.small"}}
        out = svc.classify_residual(entry, change=change)
        assert out["category"] == svc.CATEGORY_ATTRIBUTE_GAP
        assert out["severity"] == "medium"

    def test_classify_report_shape_and_categories(self):
        report = _residual_report()
        out = svc.classify_report(report)
        assert out["convergence"] == "residual"
        assert out["iterationsUsed"] == 5
        assert out["residualSummary"] == {"create": 0, "update": 2, "destroy": 1}
        assert out["categories"][svc.CATEGORY_DESTROY_RISK] == 1
        assert out["categories"][svc.CATEGORY_IAM_ROUGH_EDGE] == 1
        assert out["categories"][svc.CATEGORY_ATTRIBUTE_GAP] == 1
        assert "advice" in out and out["advice"][svc.CATEGORY_DESTROY_RISK]

    def test_classify_report_converged(self):
        out = svc.classify_report(_converged_report())
        assert out["convergence"] == "converged"
        assert out["residualCount"] == 0
        assert out["residualSummary"] == {"create": 0, "update": 0, "destroy": 0}

    def test_classify_report_ndjson_fallback(self, tmp_path: Path):
        rd = tmp_path / "reports"
        rd.mkdir()
        residuals = _residual_report()["residuals"]
        (rd / "residuals.ndjson").write_text("".join(json.dumps(r) + "\n" for r in residuals))
        out = svc.classify_report({}, report_dir=rd)
        assert out["convergence"] == "residual"
        assert len(out["residuals"]) == 3  # 4 ledger lines, 3 distinct addresses


# ---------------------------------------------------------------------------
# Workspace assembly
# ---------------------------------------------------------------------------


class TestWorkspace:
    def test_build_workspace_writes_both_files(self, tmp_path: Path):
        ws, payloads = svc.build_workspace(tmp_path, SESSION_ID, REGION, SAMPLE_ITEMS)
        assert (ws / "providers.tf").exists()
        assert (ws / "imports.tf").exists()
        assert set(payloads) == {"providers.tf", "imports.tf"}
        assert b"import {" in payloads["imports.tf"]

    def test_build_workspace_rejects_unsafe_session_id(self, tmp_path: Path):
        with pytest.raises(GenerateError):
            svc.build_workspace(tmp_path, "../escape", REGION, SAMPLE_ITEMS)

    def test_prune_removes_old_runs(self, tmp_path: Path):
        old = tmp_path / "sess-x" / "run-old"
        old.mkdir(parents=True)
        (old / "junk").write_text("x")
        import os
        import time

        stamp = time.time() - 48 * 3600
        os.utime(old, (stamp, stamp))
        removed = svc.prune_old_runs(tmp_path, retention_hours=24)
        assert removed == 1
        assert not old.exists()


# ---------------------------------------------------------------------------
# run_generate orchestration
# ---------------------------------------------------------------------------


def _run(coro):
    return asyncio.run(coro)


class TestRunGenerate:
    def test_converged_path_marks_review_ready_and_persists_artifacts(self, tmp_path: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        runner = FakeRunner(exit_code=0, report=_converged_report())
        result = _run(svc.run_generate(adapter, SESSION_ID, loop_runner=runner, root=tmp_path))

        assert result["status"] == "review_ready"
        assert result["convergence"] == "converged"
        assert result["iterationsUsed"] == 2
        assert adapter.status_updates == ["generating", "review_ready"]

        inserts = [w for w in adapter.writes if "INSERT INTO import_artifacts" in w["sql"]]
        kinds = [(w["params"]["kind"], w["params"]["name"]) for w in inserts]
        assert ("skeleton", "providers.tf") in kinds
        assert ("import_blocks", "imports.tf") in kinds
        assert ("residual_diff", "residuals.ndjson") in kinds
        assert kinds.count(("report", "report.json")) == 1
        assert ("report", "report.md") in kinds
        # locators are RELATIVE to the artifact root (no server topology in DB)
        for w in inserts:
            assert not w["params"]["locator"].startswith("/")
            assert ".." not in w["params"]["locator"]
        # the report row's meta carries the FE-facing summary
        report_meta = json.loads(next(w for w in inserts if w["params"]["name"] == "report.json")["params"]["meta_json"])
        assert report_meta["convergence"] == "converged"
        assert report_meta["residualSummary"] == {"create": 0, "update": 0, "destroy": 0}

    def test_residual_path_still_review_ready_with_classification(self, tmp_path: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        runner = FakeRunner(exit_code=2, report=_residual_report())
        result = _run(svc.run_generate(adapter, SESSION_ID, loop_runner=runner, root=tmp_path))

        assert result["status"] == "review_ready"
        assert result["convergence"] == "residual"
        assert result["residualSummary"] == {"create": 0, "update": 2, "destroy": 1}
        assert result["categories"][svc.CATEGORY_DESTROY_RISK] == 1
        assert adapter.status_updates == ["generating", "review_ready"]

    def test_engine_crash_marks_failed_and_raises(self, tmp_path: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        runner = FakeRunner(exit_code=1, report=None, write_files=False)
        with pytest.raises(GenerateError):
            _run(svc.run_generate(adapter, SESSION_ID, loop_runner=runner, root=tmp_path))
        assert adapter.status_updates == ["generating", "failed"]
        failed = next(w for w in adapter.writes if w["params"].get("status") == "failed")
        errors = json.loads(failed["params"]["errors"])
        assert errors[0]["phase"] == "generate"
        assert "boom" in errors[0]["error"]

    def test_wrong_status_is_not_ready_409(self, tmp_path: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "pending"})
        with pytest.raises(SessionNotReady) as ei:
            _run(svc.run_generate(adapter, SESSION_ID, root=tmp_path))
        assert ei.value.http_status == 409
        assert adapter.status_updates == []  # never flipped before the guard

    def test_missing_session_raises_lookup(self, tmp_path: Path):
        adapter = FakeAdapter(session=None)
        with pytest.raises(LookupError):
            _run(svc.run_generate(adapter, "nope", root=tmp_path))

    def test_nothing_selected_is_422(self, tmp_path: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"},
                              inventory=[], selected_count=0)
        with pytest.raises(SessionNotReady) as ei:
            _run(svc.run_generate(adapter, SESSION_ID, root=tmp_path))
        assert ei.value.http_status == 422

    def test_iteration_budget_ceiling_enforced(self, tmp_path: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        with pytest.raises(SessionNotReady):
            _run(svc.run_generate(adapter, SESSION_ID, max_iterations=999, root=tmp_path))

    def test_regeneration_replaces_previous_artifacts(self, tmp_path: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        runner = FakeRunner(exit_code=0, report=_converged_report())
        _run(svc.run_generate(adapter, SESSION_ID, loop_runner=runner, root=tmp_path))
        deletes = [w for w in adapter.writes if "DELETE FROM import_artifacts" in w["sql"]]
        assert len(deletes) == 1
        assert deletes[0]["params"]["sid"] == SESSION_ID

    def test_max_iterations_passed_to_runner(self, tmp_path: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        runner = FakeRunner(exit_code=0, report=_converged_report())
        _run(svc.run_generate(adapter, SESSION_ID, max_iterations=3, loop_runner=runner, root=tmp_path))
        assert runner.calls[0]["max_iterations"] == 3


# ---------------------------------------------------------------------------
# Default loop runner (docker argv contract) — fake _spawn, no docker needed
# ---------------------------------------------------------------------------


class FakeProc:
    def __init__(self, returncode: int, out: bytes = b"", err: bytes = b""):
        self.returncode = returncode
        self.stdout = _FakeStream(out)
        self.stderr = _FakeStream(err)

    async def wait(self):
        return self.returncode


class _FakeStream:
    def __init__(self, data: bytes):
        self.data = data

    async def read(self, _n: int):
        return self.data


class TestDefaultLoopRunner:
    def test_missing_docker_is_a_loud_error(self, monkeypatch):
        monkeypatch.setenv("DOCKER_BIN", "/nonexistent/docker-cli")
        with pytest.raises(GenerateError):
            asyncio.run(svc.default_loop_runner(Path("/tmp/ws"), Path("/tmp/rep")))

    def test_argv_contract_and_image_probe(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("DOCKER_BIN", "docker")
        monkeypatch.setenv("IMPORT_SCAN_IMAGE", "iacgenie-runner-scan:test-tag")
        spawned: List[List[str]] = []

        async def fake_spawn(argv, *, timeout_seconds=None):
            spawned.append(list(argv))
            if argv[1] == "image":
                return FakeProc(0)
            # simulate the engine writing its report into the mounted dir
            report_dir = tmp_path / "reports"
            report_dir.mkdir(exist_ok=True)
            payload = json.dumps(_converged_report()).encode()
            (report_dir / "report.json").write_bytes(payload)
            return FakeProc(0, out=b"converged")

        monkeypatch.setattr(svc, "_spawn", fake_spawn)
        ws = tmp_path / "ws"
        ws.mkdir()
        rep = tmp_path / "reports"
        outcome = asyncio.run(svc.default_loop_runner(ws, rep, max_iterations=4))

        assert outcome.exit_code == 0
        assert outcome.report is not None and outcome.report["status"] == "converged"
        probe, run_cmd = spawned
        # DOCKER_BIN resolves through PATH (here: /usr/local/bin/docker)
        assert Path(probe[0]).name == "docker"
        assert probe[1:3] == ["image", "inspect"]
        assert Path(run_cmd[0]).name == "docker"
        assert run_cmd[1:4] == ["run", "--rm", "-v"][:3] or run_cmd[1:3] == ["run", "--rm"]
        assert f"{ws}:/workspace" in run_cmd
        assert f"{rep}:/reports" in run_cmd
        assert "iacgenie-scan-converge" in run_cmd
        # explicit checks on the tail contract
        tail = run_cmd[run_cmd.index("iacgenie-scan-converge"):]
        assert tail == ["iacgenie-scan-converge", "-w", "/workspace", "-o", "/reports", "-n", "4"]
        # NO credentials anywhere in argv
        assert not any("AWS_" in arg.upper() for arg in run_cmd)


# ---------------------------------------------------------------------------
# Router surface
# ---------------------------------------------------------------------------


class TestRouterGenerate:
    def test_async_dispatch_answers_202(self, tmp_root: Path, monkeypatch):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        client = _make_client(adapter, OWNER)
        dispatched: List[Dict[str, Any]] = []
        monkeypatch.setattr(gen_router_mod, "_dispatch_task",
                            lambda name, *, kwargs: dispatched.append({"name": name, **kwargs}))
        resp = client.post(f"/api/import/sessions/{SESSION_ID}/generate", json={})
        assert resp.status_code == 202
        body = resp.json()
        assert body["status"] == "generating"
        assert body["taskId"] == "celery_worker.import_generate"
        assert dispatched[0]["name"] == "celery_worker.import_generate"
        assert dispatched[0]["session_id"] == SESSION_ID

    def test_unknown_session_404(self, tmp_root: Path):
        adapter = FakeAdapter(session=None)
        client = _make_client(adapter, OWNER)
        resp = client.post(f"/api/import/sessions/nope/generate", json={})
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "IMPORT_SESSION_NOT_FOUND"

    def test_wrong_status_409(self, tmp_root: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanning"})
        client = _make_client(adapter, OWNER)
        resp = client.post(f"/api/import/sessions/{SESSION_ID}/generate", json={})
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "IMPORT_SESSION_NOT_GENERATABLE"

    def test_nothing_selected_422(self, tmp_root: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"},
                              selected_count=0)
        client = _make_client(adapter, OWNER)
        resp = client.post(f"/api/import/sessions/{SESSION_ID}/generate", json={})
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "IMPORT_NOTHING_SELECTED"

    def test_member_is_forbidden_403(self, tmp_root: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"},
                              role_probe="member")
        client = _make_client(adapter, MEMBER)
        resp = client.post(f"/api/import/sessions/{SESSION_ID}/generate", json={})
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "IMPORT_MANAGER_REQUIRED"

    def test_dispatch_failure_marks_failed_502(self, tmp_root: Path, monkeypatch):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        client = _make_client(adapter, OWNER)

        def boom(name, *, kwargs):
            raise ConnectionError("broker down")

        monkeypatch.setattr(gen_router_mod, "_dispatch_task", boom)
        resp = client.post(f"/api/import/sessions/{SESSION_ID}/generate", json={})
        assert resp.status_code == 502
        assert resp.json()["detail"]["code"] == "IMPORT_DISPATCH_FAILED"
        assert "failed" in adapter.status_updates

    def test_sync_mode_returns_full_summary(self, tmp_root: Path, monkeypatch):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        client = _make_client(adapter, OWNER)
        runner = FakeRunner(exit_code=2, report=_residual_report())
        monkeypatch.setattr(svc, "default_loop_runner", runner)
        resp = client.post(f"/api/import/sessions/{SESSION_ID}/generate",
                           json={"async_mode": False, "max_iterations": 2})
        assert resp.status_code == 202  # route-level status code; body is the summary
        body = resp.json()
        assert body["status"] == "review_ready"
        assert body["convergence"] == "residual"
        assert body["residualSummary"] == {"create": 0, "update": 2, "destroy": 1}


class TestRouterArtifactsAndReport:
    def _artifact_fixture(self, tmp_root: Path):
        """Run a real generate through the service, then serve its rows."""
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"})
        runner = FakeRunner(exit_code=2, report=_residual_report())
        summary = asyncio.run(svc.run_generate(adapter, SESSION_ID, loop_runner=runner, root=tmp_root))
        # rebuild the adapter's artifact rows from what was INSERTed
        rows = []
        for w in adapter.writes:
            if "INSERT INTO import_artifacts" in w["sql"]:
                p = w["params"]
                rows.append({
                    "id": p["id"], "session_id": p["session_id"], "kind": p["kind"],
                    "name": p["name"], "storage": p["storage"], "locator": p["locator"],
                    "size_bytes": p["size_bytes"], "sha256": p["sha256"],
                    "meta_json": p["meta_json"], "created_at": p["created_at"],
                })
        adapter.artifacts = rows
        return adapter, summary

    def test_artifacts_endpoint_fe_contract(self, tmp_root: Path):
        adapter, summary = self._artifact_fixture(tmp_root)
        client = _make_client(adapter, OWNER)
        resp = client.get(f"/api/import/sessions/{SESSION_ID}/artifacts")
        assert resp.status_code == 200
        body = resp.json()
        # FE reads residual_summary SNAKE_CASE with create/update/destroy ints
        assert body["residual_summary"] == {"create": 0, "update": 2, "destroy": 1}
        assert body["convergence"] == "residual"
        kinds = {(a["kind"], a["name"]) for a in body["artifacts"]}
        assert ("import_blocks", "imports.tf") in kinds
        assert ("report", "report.json") in kinds
        imports_entry = next(a for a in body["artifacts"] if a["name"] == "imports.tf")
        assert "import {" in imports_entry["content"]
        assert imports_entry["url"] is None

    def test_report_endpoint_classifies_persisted_files(self, tmp_root: Path):
        adapter, summary = self._artifact_fixture(tmp_root)
        client = _make_client(adapter, OWNER)
        resp = client.get(f"/api/import/sessions/{SESSION_ID}/report")
        assert resp.status_code == 200
        body = resp.json()
        assert body["convergence"] == "residual"
        assert body["residualSummary"] == {"create": 0, "update": 2, "destroy": 1}
        cats = body["categories"]
        assert cats[svc.CATEGORY_DESTROY_RISK] == 1
        assert cats[svc.CATEGORY_IAM_ROUGH_EDGE] == 1
        assert any(r["category"] == svc.CATEGORY_DESTROY_RISK for r in body["residuals"])
        assert body["advice"][svc.CATEGORY_DESTROY_RISK]

    def test_report_without_generation_404(self, tmp_root: Path):
        adapter = FakeAdapter(session={"id": SESSION_ID, "project_id": PROJECT,
                                       "region": REGION, "status": "scanned"},
                              artifacts=[])
        client = _make_client(adapter, OWNER)
        resp = client.get(f"/api/import/sessions/{SESSION_ID}/report")
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "IMPORT_NO_REPORT"

    def test_unknown_session_404_on_reads(self, tmp_root: Path):
        adapter = FakeAdapter(session=None)
        client = _make_client(adapter, OWNER)
        assert client.get(f"/api/import/sessions/nope/artifacts").status_code == 404
        assert client.get(f"/api/import/sessions/nope/report").status_code == 404


# ---------------------------------------------------------------------------
# Migration sanity (filesystem-walked chain, single head invariant)
# ---------------------------------------------------------------------------


class TestMigration033:
    def test_chain_and_shapes(self):
        assert MIGRATION_FILE.exists(), "migration 033 must exist for the chain test"
        text = MIGRATION_FILE.read_text(encoding="utf-8")
        assert 'revision = "033"' in text
        assert 'down_revision = "032"' in text
        assert "CREATE TABLE IF NOT EXISTS import_artifacts" in text
        for kind in ("skeleton", "import_blocks", "residual_diff", "report"):
            assert f"'{kind}'" in text
        # the widened status CHECK must admit the FE-polled states
        assert "'generating'" in text and "'review_ready'" in text
        assert "idx_import_artifacts_session" in text