# SPDX-License-Identifier: MPL-2.0
"""F7.3 drafting agent - stubbed transport, no network, no model.

The agent's contract is unusually behavioural: it must PARSE, VALIDATE, RETRY
ONCE and then REFUSE. Each of those branches gets a test here, because the
failure modes are the product: a drafting agent that quietly accepts an invented
file path is worse than one that errors, since its output flows into an approval
screen.

The transport is replaced by ``client_factory`` returning a stub async client that
records every request. That single seam covers all four scenarios below - valid
JSON, fenced JSON, a hallucinated path, and garbage - without a socket, a broker
or a GPU.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_remediation_agent.py -q
"""

import asyncio
import json as json_lib
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

# Set required env var for remediation agent tests
os.environ.setdefault("CUSTOM_API_BASE", "http://test-local:1234/v1")

from agents.remediation_agent import (  # noqa: E402
    RemediationDraftError,
    RemediationDraftingAgent,
    resolve_endpoint,
    resolve_model,
)

MAIN_TF = 'resource "aws_security_group" "web" {\n  ingress {\n    cidr_blocks = ["0.0.0.0/0"]\n  }\n}\n'


# ---------------------------------------------------------------------------
# Stub transport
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
        # NB: the keyword really is ``json`` (httpx spells it that way), which
        # shadows the module inside this method - hence ``json_lib`` below.
        self.requests.append({"url": url, "json": json, "timeout": timeout})
        reply = self.replies.pop(0) if self.replies else "{}"
        if isinstance(reply, Exception):
            raise reply
        return StubResponse(reply if isinstance(reply, str) else json_lib.dumps(reply))


def _context(files: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    return {
        "project_id": "proj-agent",
        "generated_at": "2026-03-01T12:00:00+00:00",
        "manifest": {},
        "trigger": {"available": True, "source": "manual", "event": {"source": "manual"}},
        "repo_head": {
            "available": True,
            "root": "/work/proj-agent",
            "head_sha": "deadbeef",
            "log": ["deadbeef 2026-02-27 baseline"],
            "files": files if files is not None else {"main.tf": MAIN_TF},
        },
        "state_summary": {"available": False, "reason": "state indexing lands with F2.x"},
        "live_attributes": {"available": False, "reason": "live cloud refresh lands with F2.x/F5 seams"},
        "change_history": {"available": False, "reason": "no database adapter connected"},
        "policy_pack": {"available": False, "reason": "policies repo bootstrap lands with F7.12"},
        "well_architected": {"available": True, "excerpts": []},
        "past_resolutions": {"available": False, "reason": "no database adapter connected"},
    }


def _proposal(path: str = "main.tf", **overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "title": "Scope SSH ingress to the office CIDR",
        "summary": "The security group allows 0.0.0.0/0 on port 22; narrow it.",
        "reasoning": "Minimal converging change: replace the CIDR block. No destroys.",
        "expected_outcome": "SG ingress converges to code; no destroys",
        "unified_diff": "--- a/main.tf\n+++ b/main.tf\n@@ -1,3 +1,3 @@\n-0.0.0.0/0\n+10.0.0.0/8\n",
        "diff_files": [
            {
                "path": path,
                "before": 'ingress {\n  cidr_blocks = ["0.0.0.0/0"]\n}\n',
                "after": 'ingress {\n  cidr_blocks = ["10.0.0.0/8"]\n}\n',
            }
        ],
        "blast_radius": {"resources_changed": 1, "resources_destroyed": 0},
    }
    payload.update(overrides)
    return payload


def _agent(replies: List[Any]) -> tuple[RemediationDraftingAgent, StubClient]:
    client = StubClient(replies)
    agent = RemediationDraftingAgent(
        endpoint="http://stub.invalid/v1/chat/completions",
        model="stub-model",
        api_key="stub-key",
        client_factory=lambda headers: client,
    )
    return agent, client


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


def test_valid_answer_is_parsed_and_counts_are_recomputed():
    agent, client = _agent([_proposal()])

    result = asyncio.run(agent.draft(_context()))

    assert result["title"].startswith("Scope SSH ingress")
    assert result["unified_diff"].startswith("--- a/main.tf")
    assert result["blast_radius"] == {"resources_changed": 1, "resources_destroyed": 0}
    entry = result["diff_files"][0]
    # Counts were OMITTED by the model, so the agent recomputes them itself.
    assert entry["added"] == 1 and entry["removed"] == 1
    assert entry["path"] == "main.tf"
    assert len(client.requests) == 1, "a valid first answer must not trigger a retry"


def test_fenced_json_is_tolerated_once():
    fenced = "```json\n" + json_lib.dumps(_proposal()) + "\n```"
    agent, _ = _agent([fenced])

    result = asyncio.run(agent.draft(_context()))

    assert result["diff_files"][0]["path"] == "main.tf"


def test_basename_reference_to_a_shown_file_is_accepted():
    context = _context(files={"infra/network/main.tf": MAIN_TF})
    agent, _ = _agent([_proposal(path="main.tf")])

    result = asyncio.run(agent.draft(context))

    assert result["diff_files"][0]["path"] == "main.tf"


def test_diff_files_only_answer_is_sufficient():
    agent, _ = _agent([_proposal(unified_diff="")])

    result = asyncio.run(agent.draft(_context()))

    assert result["unified_diff"] == ""
    assert result["diff_files"]


def test_null_blast_radius_stays_null():
    agent, _ = _agent([_proposal(blast_radius=None)])

    assert asyncio.run(agent.draft(_context()))["blast_radius"] is None


# ---------------------------------------------------------------------------
# Anti-hallucination
# ---------------------------------------------------------------------------


def test_invented_path_triggers_exactly_one_corrective_retry_then_fails():
    invented = _proposal(path="secret_backend.tf")
    agent, client = _agent([invented, invented])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_context()))

    assert boom.value.reason == "invalid_proposal"
    assert "secret_backend.tf" in boom.value.detail
    assert len(client.requests) == 2, "one retry, then refusal - never a third chance"
    correction = client.requests[1]["json"]["messages"][-1]
    assert correction["role"] == "user"
    assert "secret_backend.tf" in correction["content"], "the retry must QUOTE the violation"


def test_a_second_attempt_that_fixes_the_path_is_accepted():
    invented = _proposal(path="secret_backend.tf")
    repaired = _proposal(path="main.tf")
    agent, client = _agent([invented, repaired])

    result = asyncio.run(agent.draft(_context()))

    assert result["diff_files"][0]["path"] == "main.tf"
    assert len(client.requests) == 2


def test_missing_required_keys_are_reported_together():
    hollow = _proposal(title="", summary="", reasoning="", expected_outcome="", unified_diff="", diff_files=[])
    agent, client = _agent([hollow, hollow])

    with pytest.raises(RemediationDraftError):
        asyncio.run(agent.draft(_context()))

    correction = client.requests[1]["json"]["messages"][-1]["content"]
    for key in ("title", "summary", "reasoning", "expected_outcome", "unified_diff"):
        assert key in correction


def test_unparsable_garbage_twice_raises():
    agent, client = _agent(["sorry, I cannot help with that", "still not json"])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_context()))

    assert boom.value.reason == "bad_response"
    assert len(client.requests) == 2


def test_transport_faults_get_one_retry_then_raise():
    agent, client = _agent([ConnectionError("connection refused"), ConnectionError("again")])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_context()))

    assert boom.value.reason == "transport"
    assert len(client.requests) == 2


def test_http_error_responses_are_transport_failures():
    class BrokenResponse(StubResponse):
        def raise_for_status(self) -> None:
            raise RuntimeError("http 503")

    class BrokenClient(StubClient):
        async def post(self, url: str, *, json: Dict[str, Any], timeout: float) -> StubResponse:
            self.requests.append({"url": url, "json": json, "timeout": timeout})
            return BrokenResponse("")

    client = BrokenClient([])
    agent = RemediationDraftingAgent(client_factory=lambda headers: client)

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_context()))

    assert boom.value.reason == "transport"


def test_a_bad_context_is_refused_before_touching_the_network():
    agent, client = _agent([])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft("not a mapping"))  # type: ignore[arg-type]

    assert boom.value.reason == "bad_context"
    assert client.requests == []


# ---------------------------------------------------------------------------
# Request shape (house rules)
# ---------------------------------------------------------------------------


def test_request_disables_server_side_thinking():
    """NON-NEGOTIABLE: a thinking preamble eats the budget and truncates diffs."""
    agent, client = _agent([_proposal()])

    asyncio.run(agent.draft(_context()))

    payload = client.requests[0]["json"]
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["temperature"] == 0.1
    assert payload["max_tokens"] == 8192
    assert payload["model"] == "stub-model"


def test_authorization_header_falls_back_to_local_no_key():
    captured: Dict[str, Any] = {}

    def factory(headers: Dict[str, str]) -> StubClient:
        captured.update(headers)
        return StubClient([_proposal()])

    agent = RemediationDraftingAgent(client_factory=factory, api_key=None)
    asyncio.run(agent.draft(_context()))

    assert captured["Authorization"].startswith("Bearer ")


def test_prompt_states_the_persona_and_the_unavailable_rule():
    agent, client = _agent([_proposal()])

    asyncio.run(agent.draft(_context()))

    messages = client.requests[0]["json"]["messages"]
    assert messages[0]["role"] == "system"
    assert "guarded junior SRE" in messages[0]["content"]
    assert "STRICT JSON" in messages[0]["content"]
    user_content = messages[1]["content"]
    assert "== REPO HEAD ==" in user_content
    assert "[UNAVAILABLE:" in user_content
    assert "do not speculate" in user_content.lower()


def test_endpoint_resolution_follows_house_precedence(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("LLM_ENDPOINT", raising=False)
    monkeypatch.delenv("MODEL_NAME", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CUSTOM_API_BASE", raising=False)

    # WS1: No silent fallback — should raise when no env vars are set
    with pytest.raises(ValueError, match="No endpoint or base_url configured"):
        resolve_endpoint()

    assert resolve_endpoint("http://box:9999/v1/chat/completions") == (
        "http://box:9999/v1/chat/completions"
    )
    monkeypatch.setenv("LLM_ENDPOINT", "http://box:9999/completions")
    assert resolve_endpoint() == "http://box:9999/completions"
    monkeypatch.setenv("MODEL_NAME", "qwen-local")
    assert resolve_model() == "qwen-local"
    assert resolve_model("explicit") == "explicit"
