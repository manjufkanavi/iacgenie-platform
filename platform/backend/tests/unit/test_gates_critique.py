# SPDX-License-Identifier: MPL-2.0
"""F7.7 dual-model critique - stubbed transport, no network, no model, no broker.

The critique's contract is behavioural like the drafter's: PARSE, VALIDATE,
RETRY ONCE, then report an honest ERROR instead of a fabricated clean bill of
health. On top of that it owes the ledger two promises this file pins down:

  * the verdict is the WORST of (declared risk level, recommendation) - a
    calm recommendation cannot whitewash a scary risk level;
  * attachment to ``gate_results`` is best effort and DISCLOSED - it never
    changes the verdict.

Transport doubles are cloned from ``tests/unit/test_remediation_agent.py``
(``client_factory`` seam), and the router/celery seams are neutralised the
same way ``test_remediation_api.py`` does it.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_gates_critique.py -q
"""

import asyncio
import json as json_lib
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
import routers.gates as gates_router  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.gates import critique as critique_module  # noqa: E402
from services.gates.critique import (  # noqa: E402
    CritiqueInputError,
    load_proposal_payload,
    normalize_inline_proposal,
    proposal_has_draft_content,
    proposal_payload_from_columns,
    render_critique_prompt,
    run_critique,
    run_critique_with_attachment,
    shown_paths,
    validate_critique,
)
from services.gates.models import GateReport, Verdict  # noqa: E402

ENDPOINT = "http://localhost:9999/v1/chat/completions"


# ---------------------------------------------------------------------------
# Stub transport (same shape as the drafter's tests)
# ---------------------------------------------------------------------------


class StubResponse:
    def __init__(self, content: str, *, status_code: int = 200) -> None:
        self._content = content
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self) -> Dict[str, Any]:
        return {"choices": [{"message": {"content": self._content}, "finish_reason": "stop"}]}


class StubClient:
    """Records requests and replays scripted replies in order."""

    def __init__(self, replies: List[Any], headers: Optional[Dict[str, str]] = None) -> None:
        self.replies = list(replies)
        self.headers = headers or {}
        self.requests: List[Dict[str, Any]] = []

    async def __aenter__(self) -> "StubClient":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def post(self, url: str, *, json: Dict[str, Any], timeout: float) -> StubResponse:
        self.requests.append({"url": url, "json": json, "timeout": timeout})
        reply = self.replies.pop(0) if self.replies else "{}"
        if isinstance(reply, Exception):
            raise reply
        return StubResponse(reply if isinstance(reply, str) else json_lib.dumps(reply))


def _factory_for(client: StubClient):
    def _make(headers: Dict[str, str]) -> StubClient:
        return client

    return _make


# ---------------------------------------------------------------------------
# Fixtures: a drafted proposal and a well-formed critique
# ---------------------------------------------------------------------------


def _proposal(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "proposal_id": "prop-1",
        "project_id": "proj-1",
        "status": "drafted",
        "title": "Scope SSH ingress to the office CIDR",
        "summary": "The security group allows 0.0.0.0/0 on port 22; narrow it.",
        "reasoning": "Minimal converging change: replace the CIDR block. No destroys.",
        "expected_outcome": "SG ingress converges to code; no destroys",
        "unified_diff": "--- a/main.tf\n+++ b/main.tf\n@@ -1,3 +1,3 @@\n-0.0.0.0/0\n+10.0.0.0/8\n",
        "diff_files": [
            {
                "path": "main.tf",
                "before": 'cidr_blocks = ["0.0.0.0/0"]',
                "after": 'cidr_blocks = ["10.0.0.0/8"]',
            }
        ],
        "blast_radius": {"resources_changed": 1, "resources_destroyed": 0},
    }
    payload.update(overrides)
    return payload


def _critique_reply(**overrides: Any) -> Dict[str, Any]:
    reply: Dict[str, Any] = {
        "risk_level": "low",
        "recommendation": "safe_to_apply",
        "summary": "The narrowing is scoped to one SG; no destroys visible in the diff.",
        "could_go_wrong": [
            {
                "scenario": "Office NAT egress IPs rotate and lock administrators out",
                "likelihood": "low",
                "impact": "SSH access lost until the CIDR list is refreshed",
                "mitigation": "Document the CIDR rotation runbook before apply",
                "affected_paths": ["main.tf"],
            }
        ],
        "hidden_destroys": [],
        "missing_information": [],
    }
    reply.update(overrides)
    return reply


async def _paired(replies: List[Any], proposal: Optional[Dict[str, Any]] = None):
    client = StubClient(list(replies))
    report = await run_critique(
        proposal if proposal is not None else _proposal(),
        endpoint=ENDPOINT,
        model="critic-local",
        timeout=5.0,
        client_factory=_factory_for(client),
    )
    return report, client


def _paired_run(replies: List[Any], proposal: Optional[Dict[str, Any]] = None):
    return asyncio.run(_paired(replies, proposal))


# ---------------------------------------------------------------------------
# Verdict folding
# ---------------------------------------------------------------------------


def test_low_risk_safe_recommendation_passes() -> None:
    report, client = _paired_run([_critique_reply()])
    assert report.gate == "critique"
    assert report.verdict is Verdict.PASS
    assert len(client.requests) == 1
    codes = {reason.code for reason in report.checks[0].reasons}
    assert "critique.overall" in codes
    assert "critique.scenario_1" in codes
    assert report.meta["critique"]["risk_level"] == "low"
    assert report.meta["same_endpoint_as_drafter"] is True


def test_high_risk_folds_to_fail_even_with_calm_recommendation() -> None:
    report, _ = _paired_run(
        [_critique_reply(risk_level="high", recommendation="apply_with_caution")]
    )
    # worst(low-ish rec=WARN, high risk=FAIL) == FAIL: the scarier half wins.
    assert report.verdict is Verdict.FAIL


def test_do_not_apply_fails_even_at_low_risk() -> None:
    report, _ = _paired_run([_critique_reply(risk_level="low", recommendation="do_not_apply")])
    assert report.verdict is Verdict.FAIL


def test_medium_risk_warns() -> None:
    report, _ = _paired_run([_critique_reply(risk_level="medium", recommendation="apply_with_caution")])
    assert report.verdict is Verdict.WARN


def test_cannot_assess_is_error_never_pass() -> None:
    report, _ = _paired_run(
        [
            _critique_reply(
                risk_level="medium",
                recommendation="cannot_assess",
                could_go_wrong=[],
                missing_information=["live state snapshot was not supplied"],
            )
        ]
    )
    assert report.verdict is Verdict.ERROR


# ---------------------------------------------------------------------------
# Honesty mechanics: retry, validation, transport
# ---------------------------------------------------------------------------


def test_one_corrective_retry_then_success() -> None:
    bad = _critique_reply(could_go_wrong=[])  # empty findings + non-cannot_assess => violation
    good = _critique_reply()
    report, client = _paired_run([bad, good])
    assert len(client.requests) == 2
    assert report.verdict is Verdict.PASS
    # the corrective message must QUOTE the violation, not vaguely apologise
    retry_message = client.requests[1]["json"]["messages"][-1]["content"]
    assert "could_go_wrong" in retry_message


def test_hallucinated_path_survives_retry_as_error() -> None:
    ghost = _critique_reply(
        could_go_wrong=[
            {
                "scenario": "something",
                "likelihood": "high",
                "impact": "boom",
                "mitigation": "pray",
                "affected_paths": ["iam/never-shown.tf"],
            }
        ]
    )
    report, client = _paired_run([ghost, ghost])
    assert len(client.requests) == 2
    assert report.verdict is Verdict.ERROR
    assert report.checks[0].reasons[0].code == "critique.schema_violation"
    assert "never-shown.tf" in report.checks[0].reasons[0].message


def test_hallucinated_path_fixed_on_retry_is_accepted() -> None:
    ghost = _critique_reply(
        could_go_wrong=[
            {
                "scenario": "s",
                "likelihood": "low",
                "impact": "i",
                "mitigation": "m",
                "affected_paths": ["ghost.tf"],
            }
        ]
    )
    fixed = _critique_reply()
    report, client = _paired_run([ghost, fixed])
    assert len(client.requests) == 2
    assert report.verdict is Verdict.PASS


def test_unparsable_twice_yields_error_report() -> None:
    report, client = _paired_run(["sorry, I cannot help with that", "still not json"])
    assert len(client.requests) == 2
    assert report.verdict is Verdict.ERROR
    assert report.checks[0].reasons[0].code == "critique.bad_response"


def test_transport_fault_twice_yields_error_report() -> None:
    report, client = _paired_run([RuntimeError("connection refused"), RuntimeError("again")])
    assert len(client.requests) == 2
    assert report.verdict is Verdict.ERROR
    assert report.checks[0].reasons[0].code == "critique.transport_error"
    # the LAST fault is what the ledger cites (both are in the warnings log)
    assert "LLM call failed" in report.checks[0].reasons[0].message
    assert "again" in report.checks[0].reasons[0].message


def test_single_http_error_after_bad_json_gets_second_chance() -> None:
    # attempt 1 transport fault, attempt 2 valid: the ONE retry covers both
    report, client = _paired_run([RuntimeError("503 overloaded"), _critique_reply()])
    assert len(client.requests) == 2
    assert report.verdict is Verdict.PASS


def test_code_fence_wrapped_json_is_unwrapped() -> None:
    fenced = "```json\n" + json_lib.dumps(_critique_reply()) + "\n```"
    report, _ = _paired_run([fenced])
    assert report.verdict is Verdict.PASS


def test_enable_thinking_false_is_sent() -> None:
    _, client = _paired_run([_critique_reply()])
    body = client.requests[0]["json"]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["model"] == "critic-local"


def test_empty_proposal_is_refused_not_critiqued() -> None:
    with pytest.raises(CritiqueInputError):
        asyncio.run(run_critique({}, endpoint=ENDPOINT, client_factory=_factory_for(StubClient([]))))
    assert proposal_has_draft_content({}) is False
    assert proposal_has_draft_content({"title": "  ", "diff_files": []}) is False
    assert proposal_has_draft_content({"title": "x"}) is True


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_validate_critique_vocabularies() -> None:
    violations = validate_critique(_critique_reply(risk_level="catastrophic", recommendation="ship_it"), ["main.tf"])
    assert any("risk_level" in v for v in violations)
    assert any("recommendation" in v for v in violations)
    assert validate_critique(_critique_reply(), ["main.tf"]) == []


def test_shown_paths_include_diff_headers_and_files() -> None:
    payload = _proposal(
        diff_files=[],
        unified_diff="--- a/infra/net.tf\n+++ b/infra/net.tf\n@@ -1 +1 @@\n-old\n+new\n",
    )
    assert shown_paths(payload) == ["infra/net.tf"]


def test_render_prompt_discloses_truncation() -> None:
    huge = _proposal(unified_diff="+x" * 40_000, diff_files=[])
    text, meta = render_critique_prompt(huge)
    assert meta["truncated"] is True
    assert "[TRUNCATED]" in text


def test_payload_from_columns_decodes_json_cells() -> None:
    row = {
        "id": "prop-9",
        "project_id": "proj-9",
        "status": "drafted",
        "title": "T",
        "summary": "S",
        "reasoning": "R",
        "expected_outcome": "E",
        "diff_unified": "",
        "diff_files_json": json_lib.dumps([{"path": "a.tf", "before": "1", "after": "2"}]),
        "blast_radius_json": None,
        "context_manifest_json": json_lib.dumps({"repo_head": {"available": True}}),
    }
    payload = proposal_payload_from_columns(row)
    assert payload["proposal_id"] == "prop-9"
    assert payload["diff_files"][0]["path"] == "a.tf"
    assert payload["blast_radius"] is None
    assert payload["context_manifest"]["repo_head"]["available"] is True


def test_normalize_inline_proposal_maps_aliases() -> None:
    payload = normalize_inline_proposal(
        {"id": "inline-1", "diff_unified": "--- a/x\n+++ b/x\n", "diff_files": [{"path": "x"}]}
    )
    assert payload["proposal_id"] == "inline-1"
    assert payload["diff_files"][0]["path"] == "x"
    assert proposal_has_draft_content(payload) is True


# ---------------------------------------------------------------------------
# Persistence seams: attachment + loader (fake adapters, no DB)
# ---------------------------------------------------------------------------


class RecordingAdapter:
    def __init__(self, rows: Optional[List[Any]] = None) -> None:
        self.rows = rows if rows is not None else []
        self.commands: List[Dict[str, Any]] = []
        self.queries: List[Dict[str, Any]] = []

    def execute_command(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        # SELECTs travel through execute_command in this house (the worker's
        # _remediation_execute prefers it), so commands must serve rows too.
        self.commands.append({"sql": sql, "params": params})
        return list(self.rows)

    def execute_query(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        self.queries.append({"sql": sql, "params": params})
        return list(self.rows)


def test_attachment_writes_critique_row_best_effort() -> None:
    adapter = RecordingAdapter()
    out = asyncio.run(
        run_critique_with_attachment(
            _proposal(),
            proposal_id="prop-1",
            adapter=adapter,
            endpoint=ENDPOINT,
            timeout=5.0,
            client_factory=_factory_for(StubClient([_critique_reply()])),
        )
    )
    assert out["attachment"]["attached"] is True
    assert out["report"]["gate"] == "critique"
    insert = adapter.commands[-1]
    assert "INSERT INTO gate_results" in insert["sql"]
    assert insert["params"]["gate"] == "critique"
    assert insert["params"]["proposal_id"] == "prop-1"
    assert insert["params"]["verdict"] == "pass"


def test_attachment_without_database_degrades_honestly() -> None:
    # No adapter anywhere in this process: the verdict stands, the descriptor
    # says the report was NOT persisted (silence would be indistinguishable
    # from a successful write).
    out = asyncio.run(
        run_critique_with_attachment(
            _proposal(),
            proposal_id="prop-1",
            endpoint=ENDPOINT,
            timeout=5.0,
            client_factory=_factory_for(StubClient([_critique_reply()])),
            # result_store._current_adapter finds no app_factory adapter in tests
        )
    )
    assert out["report"]["verdict"] is not None
    # Either attached (a stray dev DB exists) or honestly disclosed as not:
    assert isinstance(out["attachment"], dict)
    assert "attached" in out["attachment"]


def test_loader_shapes_a_named_row() -> None:
    adapter = RecordingAdapter(
        rows=[
            {
                "id": "prop-2",
                "project_id": "proj-2",
                "status": "drafted",
                "title": "T",
                "summary": "",
                "reasoning": "",
                "expected_outcome": "",
                "diff_unified": "",
                "diff_files_json": "[]",
                "blast_radius_json": "null",
                "context_manifest_json": "null",
            }
        ]
    )
    payload = asyncio.run(load_proposal_payload("prop-2", adapter=adapter))
    assert payload is not None
    assert payload["proposal_id"] == "prop-2"
    assert proposal_has_draft_content(payload) is True


def test_loader_absent_row_and_blank_id_are_none() -> None:
    adapter = RecordingAdapter(rows=[])
    assert asyncio.run(load_proposal_payload("nope", adapter=adapter)) is None
    assert asyncio.run(load_proposal_payload("", adapter=adapter)) is None
    assert asyncio.run(load_proposal_payload(None, adapter=adapter)) is None


# ---------------------------------------------------------------------------
# Router surface (minimal app, auth overridden, engine stubbed)
# ---------------------------------------------------------------------------


def _gates_client() -> TestClient:
    app = FastAPI()
    app.include_router(gates_router.router)
    app.dependency_overrides[verify_access_token] = lambda: {"uid": "u-1", "role": "admin"}
    return TestClient(app)


@pytest.fixture()
def stubbed_engine(monkeypatch: pytest.MonkeyPatch):
    """Neutralise the router's engine seams; returns the call recorder.

    ``calls['loader_payload']`` decides what the persisted-proposal loader
    'finds' (None => 404; a contentless dict => 422; a drafted dict => 200).
    """
    calls: Dict[str, Any] = {"loader_payload": None}

    async def fake_run_critique(payload: Dict[str, Any], **kwargs: Any) -> GateReport:
        calls["payload"] = payload
        return GateReport(
            gate="critique",
            verdict=Verdict.WARN,
            checks=[],
            started_at="2026-03-01T12:00:00+00:00",
            finished_at="2026-03-01T12:00:01+00:00",
            meta={"critique": {"risk_level": "medium", "recommendation": "apply_with_caution"}},
        )

    async def fake_attach(report: GateReport, *, proposal_id: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        calls["attach_proposal_id"] = proposal_id
        return {"attached": False, "reason": "stubbed in test"}

    async def fake_load(proposal_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        calls["loaded_id"] = proposal_id
        return calls.get("loader_payload")

    monkeypatch.setattr(gates_router, "run_critique", fake_run_critique)
    monkeypatch.setattr(gates_router, "attach_gate_report", fake_attach)
    monkeypatch.setattr(gates_router, "load_proposal_payload", fake_load)
    return calls


def test_router_requires_exactly_one_source(stubbed_engine) -> None:
    client = _gates_client()
    resp = client.post("/api/gates/critique", json={})
    assert resp.status_code == 422
    resp = client.post(
        "/api/gates/critique",
        json={"proposal_id": "prop-1", "proposal": {"title": "t", "summary": "s"}},
    )
    assert resp.status_code == 422


def test_router_rejects_contentless_inline_proposal(stubbed_engine) -> None:
    client = _gates_client()
    resp = client.post("/api/gates/critique", json={"proposal": {"foo": "bar"}})
    assert resp.status_code == 422


def test_router_critiques_inline_payload(stubbed_engine) -> None:
    client = _gates_client()
    resp = client.post(
        "/api/gates/critique",
        json={"proposal": {"title": "t", "summary": "s", "diff_files": [{"path": "main.tf", "before": "a", "after": "b"}]}},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["overall_verdict"] == "warn"
    assert body["gates"][0]["gate"] == "critique"
    assert body["attachment"] == {"attached": False, "reason": "stubbed in test"}
    assert body["requested"]["source"] == "inline"
    assert stubbed_engine["attach_proposal_id"] is None


def test_router_404_for_unknown_proposal(stubbed_engine) -> None:
    # loader_payload stays None => "no such row"
    client = _gates_client()
    resp = client.post("/api/gates/critique", json={"proposal_id": "missing"})
    assert resp.status_code == 404
    assert stubbed_engine["loaded_id"] == "missing"


def test_router_422_for_undrafted_proposal(stubbed_engine) -> None:
    # the loader FINDS a row whose draft never landed: refusing to critique
    # nothing is the honest answer, not a manufactured verdict.
    stubbed_engine["loader_payload"] = {
        "proposal_id": "prop-blank",
        "title": "",
        "summary": "",
        "reasoning": "",
        "expected_outcome": "",
        "unified_diff": "",
        "diff_files": [],
    }
    client = _gates_client()
    resp = client.post("/api/gates/critique", json={"proposal_id": "prop-blank"})
    assert resp.status_code == 422


def test_router_attaches_for_persisted_proposal(stubbed_engine) -> None:
    stubbed_engine["loader_payload"] = {
        "proposal_id": "prop-7",
        "title": "t",
        "summary": "s",
        "reasoning": "r",
        "expected_outcome": "e",
        "unified_diff": "",
        "diff_files": [{"path": "main.tf", "before": "a", "after": "b"}],
    }
    client = _gates_client()
    resp = client.post("/api/gates/critique", json={"proposal_id": "prop-7"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["requested"]["source"] == "persisted"
    assert stubbed_engine["attach_proposal_id"] == "prop-7"


# ---------------------------------------------------------------------------
# Celery task containment
# ---------------------------------------------------------------------------


def test_critique_task_without_id_is_skipped() -> None:
    out = celery_worker.remediation_critique("")
    assert out["status"] == "skipped"


def test_critique_task_without_adapter_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: None)
    out = celery_worker.remediation_critique("prop-1")
    assert out == {"proposal_id": "prop-1", "status": "skipped", "error": "no database adapter"}


def test_critique_task_skips_undrafted_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        celery_worker,
        "_get_optional_adapter",
        lambda: RecordingAdapter(
            rows=[
                {
                    "id": "prop-1",
                    "project_id": "proj-1",
                    "status": "drafted",
                    "title": None,
                    "summary": None,
                    "reasoning": None,
                    "expected_outcome": None,
                    "diff_unified": None,
                    "diff_files_json": None,
                    "blast_radius_json": None,
                    "context_manifest_json": None,
                }
            ]
        ),
    )
    out = celery_worker.remediation_critique("prop-1")
    assert out["status"] == "skipped"
    assert "no drafted content" in out["error"]


def test_critique_task_happy_path_logs_with_proposal(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {
        "id": "prop-3",
        "project_id": "proj-3",
        "status": "drafted",
        "title": "T",
        "summary": "S",
        "reasoning": "R",
        "expected_outcome": "E",
        "diff_unified": "",
        "diff_files_json": json_lib.dumps([{"path": "main.tf", "before": "a", "after": "b"}]),
        "blast_radius_json": None,
        "context_manifest_json": None,
    }
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: RecordingAdapter(rows=[row]))

    captured: Dict[str, Any] = {}

    async def fake_run(proposal: Dict[str, Any], *, proposal_id: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
        captured["proposal_id"] = proposal_id
        captured["payload_title"] = proposal.get("title")
        return {
            "report": {
                "gate": "critique",
                "verdict": "warn",
                "meta": {"critique": {"risk_level": "medium", "recommendation": "apply_with_caution"}},
            },
            "attachment": {"attached": True, "result_id": "r1"},
        }

    monkeypatch.setattr(critique_module, "run_critique_with_attachment", fake_run)
    out = celery_worker.remediation_critique("prop-3")
    assert out["status"] == "critiqued"
    assert out["verdict"] == "warn"
    assert out["risk_level"] == "medium"
    assert captured["proposal_id"] == "prop-3"
    assert captured["payload_title"] == "T"


def test_critique_enqueue_helper_reports_broker_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_proposal_id: str) -> None:
        raise RuntimeError("broker unreachable")

    monkeypatch.setattr(celery_worker.remediation_critique, "delay", boom)
    assert celery_worker._queue_remediation_critique("prop-1") is False

    queued: List[str] = []
    monkeypatch.setattr(celery_worker.remediation_critique, "delay", queued.append)
    assert celery_worker._queue_remediation_critique("prop-2") is True
    assert queued == ["prop-2"]

def test_named_row_reads_sqlalchemy_row_shape():
    """T14 (kanban t_c9685858): F7.7 critique must find proposals on live Rows."""
    from _row_shape_fakes import _Row

    record = critique_module._named_row(_Row({"id": "prop-1", "status": "drafted"}))
    assert record == {"id": "prop-1", "status": "drafted"}


def test_fetch_gate_results_maps_row_shape_rows():
    """T14 site #13: non-dict Rows must be MAPPED, not dropped into silence."""
    from _row_shape_fakes import _Row
    from services.gates import result_store

    class RowShapeResultAdapter:
        async def execute_query(self, sql, params=None):
            return [_Row({
                "id": "gr-1",
                "proposal_id": "prop-1",
                "gate": "critic",
                "verdict": "pass",
                "reasons_json": '["looks safe"]',
                "report_json": None,
                "ran_at": None,
            })]

    results = asyncio.run(result_store.fetch_gate_results("prop-1", adapter=RowShapeResultAdapter()))
    assert len(results) == 1, "a Row-shaped verdict was dropped instead of mapped"
    assert results[0]["gate"] == "critic"
    assert results[0]["verdict"] == "pass"
    assert results[0]["reasons"] == ["looks safe"]
