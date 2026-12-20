# SPDX-License-Identifier: MPL-2.0
"""P2a security-fix drafting agent - stubbed transport, no network, no model.

Doubling strategy cloned from ``tests/unit/test_remediation_agent.py``: the
transport is replaced by ``client_factory`` returning a stub async client that
records every request. The interesting behaviours are the same as the parent
agent (parse, validate, retry ONCE, refuse) PLUS the no-suppression guarantee:
a proposal that silences a finding via .trivyignore/.checkov.yaml/policy paths
or inline skip markers must fail validation and be refused as
``suppression_violation``.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_security_fix_agent.py -q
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

from agents.remediation_agent import RemediationDraftError  # noqa: E402
from agents.security_fix_agent import (  # noqa: E402
    SecurityFixDraftingAgent,
    render_security_prompt,
    validate_no_suppression,
)

MAIN_TF = (
    'resource "aws_s3_bucket" "b" {\n'
    '  bucket = "iacgenie-data"\n'
    '  acl    = "public-read"\n'
    "}\n"
)

FINDING = {
    "scanner": "trivy",
    "check_id": "AWS-0026",
    "severity": "HIGH",
    "file": "main.tf",
    "line": 1,
    "message": "S3 bucket does not have public access block",
}


def _request(**overrides: Any) -> Dict[str, Any]:
    request: Dict[str, Any] = {
        "project_id": "proj-sec",
        "source_session_id": "sess-abc",
        "findings": [dict(FINDING)],
        "files": [{"path": "main.tf", "content": MAIN_TF}],
    }
    request.update(overrides)
    return request


def _proposal(path: str = "main.tf", **overrides: Any) -> Dict[str, Any]:
    """A clean code fix: drop the public ACL, add an access-block resource."""
    payload: Dict[str, Any] = {
        "title": "Block public access on the S3 bucket",
        "summary": "The bucket sets acl=public-read; remove it and block public access.",
        "reasoning": "Minimal converging change: fix the code, no destroys.",
        "expected_outcome": "Bucket is private; no destroys",
        "unified_diff": "",
        "diff_files": [
            {
                "path": path,
                "before": MAIN_TF,
                "after": (
                    'resource "aws_s3_bucket" "b" {\n'
                    '  bucket = "iacgenie-data"\n'
                    "}\n"
                    '\n'
                    'resource "aws_s3_bucket_public_access_block" "b" {\n'
                    '  bucket = aws_s3_bucket.b.id\n'
                    "  block_public_acls = true\n"
                    "}\n"
                ),
            }
        ],
        "blast_radius": {"resources_changed": 1, "resources_destroyed": 0},
    }
    payload.update(overrides)
    return payload


def _dirty_proposal(path: str = ".trivyignore") -> Dict[str, Any]:
    """The forbidden answer: create a suppression file instead of fixing code."""
    return _proposal(
        path=path,
        diff_files=[{"path": path, "before": "", "after": "AWS-0026\n"}],
        unified_diff="",
    )


def _marked_proposal(marker_line: str, path: str = "main.tf") -> Dict[str, Any]:
    """The forbidden answer: 'fix' by adding an inline skip marker."""
    dirty = _proposal()
    entry = dict(dirty["diff_files"][0])
    entry["after"] = entry["after"] + marker_line + "\n"
    dirty["diff_files"] = [entry]
    return dirty


# ---------------------------------------------------------------------------
# Stub transport (local copy of test_remediation_agent.py's pattern)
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


def _agent(replies: List[Any]) -> tuple[SecurityFixDraftingAgent, StubClient]:
    client = StubClient(replies)
    agent = SecurityFixDraftingAgent(
        endpoint="http://stub.invalid/v1/chat/completions",
        model="stub-model",
        api_key="stub-key",
        client_factory=lambda headers: client,
    )
    return agent, client


# ---------------------------------------------------------------------------
# Row 1/7: acceptance shape + clean code fix
# ---------------------------------------------------------------------------


def test_findings_and_files_produce_accepted_proposal():
    agent, client = _agent([_proposal()])

    result = asyncio.run(agent.draft(_request()))

    assert set(result) == {
        "title",
        "summary",
        "reasoning",
        "expected_outcome",
        "unified_diff",
        "diff_files",
        "blast_radius",
    }
    assert result["title"].startswith("Block public access")
    entry = result["diff_files"][0]
    # Counts were OMITTED by the model, so the agent recomputes them itself.
    assert entry["added"] >= 1 and entry["removed"] >= 1
    assert entry["path"] == "main.tf"
    assert result["blast_radius"] == {"resources_changed": 1, "resources_destroyed": 0}
    assert len(client.requests) == 1, "a valid first answer must not trigger a retry"


def test_clean_code_fix_is_accepted():
    agent, client = _agent([_proposal()])

    result = asyncio.run(agent.draft(_request()))

    assert result["diff_files"][0]["path"] == "main.tf", "the shown file is patched"
    assert len(client.requests) == 1, "no retry for a clean fix"


# ---------------------------------------------------------------------------
# Row 2: prompt hygiene (D5 rules present in the system text)
# ---------------------------------------------------------------------------


def test_system_prompt_states_no_suppression_rules():
    agent, client = _agent([_proposal()])

    asyncio.run(agent.draft(_request()))

    messages = client.requests[0]["json"]["messages"]
    assert messages[0]["role"] == "system"
    system = messages[0]["content"]
    assert "guarded junior SRE" in system
    assert "STRICT JSON" in system
    for forbidden in (".trivyignore", ".checkov.yaml", "trivy:ignore", "checkov:skip"):
        assert forbidden in system, f"the system prompt must name {forbidden}"
    user_content = messages[1]["content"]
    assert "== SECURITY FINDINGS (1) ==" in user_content
    assert "== CURRENT FILE CONTENTS ==" in user_content
    assert "main.tf" in user_content


# ---------------------------------------------------------------------------
# Rows 3/4: suppression PATH rejection (exhaustive variants)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".trivyignore",
        ".trivyignore.yaml",
        ".checkov.yaml",
        "policy/main.tf",
        "infra/policy/aws.rego",
        "conftest.py",
        "main.policy",
        "sentinel/sentinel.hcl",
        "policies/x.tf",
    ],
)
def test_suppression_path_rejected(path: str):
    dirty = _dirty_proposal(path=path)
    agent, client = _agent([dirty, dirty])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_request()))

    assert boom.value.reason == "suppression_violation"
    assert len(client.requests) == 2, "one retry, then refusal - never a third chance"
    correction = client.requests[1]["json"]["messages"][-1]
    assert correction["role"] == "user"
    assert path in correction["content"], "the retry must QUOTE the offending path"


def test_new_suppression_file_in_unified_diff_rejected():
    dirty = _proposal(unified_diff="--- a/main.tf\n+++ b/.trivyignore\n@@ -0,0 +1 @@\n+AWS-0026\n")
    agent, client = _agent([dirty, dirty])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_request()))

    assert boom.value.reason == "suppression_violation"
    assert len(client.requests) == 2
    assert ".trivyignore" in client.requests[1]["json"]["messages"][-1]["content"]


# ---------------------------------------------------------------------------
# Rows 5/6: inline MARKER rejection + pre-existing-marker tolerance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "marker_line",
    [
        "#trivy:ignore:AWS-0026",
        "# checkov:skip=CKV_AWS_26: suppress",
        "  cidr_blocks = [\"0.0.0.0/0\"]  # noqa",
        "secret = \"hardcoded\"  #nosec",
    ],
)
def test_inline_marker_rejected(marker_line: str):
    dirty = _marked_proposal(marker_line)
    agent, client = _agent([dirty, dirty])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_request()))

    assert boom.value.reason == "suppression_violation"
    assert len(client.requests) == 2


def test_preexisting_marker_untouched_is_accepted():
    before = 'resource "x" "y" {\n  #trivy:ignore:AWS-0026 legacy note\n  a = 1\n}\n'
    after = 'resource "x" "y" {\n  #trivy:ignore:AWS-0026 legacy note\n  a = 2\n}\n'
    payload = _proposal(diff_files=[{"path": "main.tf", "before": before, "after": after}])
    assert validate_no_suppression(payload) == [], "Counter semantics: untouched is not added"
    agent, client = _agent([payload])

    result = asyncio.run(agent.draft(_request()))

    assert result["diff_files"][0]["path"] == "main.tf"
    assert len(client.requests) == 1


# ---------------------------------------------------------------------------
# Row 8: budget-cap parity
# ---------------------------------------------------------------------------


def test_exactly_one_corrective_retry_then_raise():
    invented = _proposal(path="secret_backend.tf")
    agent, client = _agent([invented, invented])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_request()))

    assert boom.value.reason == "invalid_proposal"
    assert "secret_backend.tf" in boom.value.detail
    assert len(client.requests) == 2, "one retry, then refusal - never a third chance"
    correction = client.requests[1]["json"]["messages"][-1]
    assert correction["role"] == "user"
    assert "secret_backend.tf" in correction["content"], "the retry must QUOTE the violation"


def test_second_attempt_fixing_suppression_is_accepted():
    dirty = _marked_proposal("#trivy:ignore:AWS-0026")
    clean = _proposal()
    agent, client = _agent([dirty, clean])

    result = asyncio.run(agent.draft(_request()))

    assert result["diff_files"][0]["path"] == "main.tf"
    assert len(client.requests) == 2


# ---------------------------------------------------------------------------
# Row 9: anti-hallucination parity
# ---------------------------------------------------------------------------


def test_invented_path_still_rejected():
    invented = _proposal(path="secret_backend.tf")
    agent, client = _agent([invented, invented])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_request()))

    assert boom.value.reason == "invalid_proposal"
    assert "secret_backend.tf" in boom.value.detail
    assert len(client.requests) == 2


# ---------------------------------------------------------------------------
# Row 10: bad context refused pre-network
# ---------------------------------------------------------------------------


def test_missing_findings_or_files_raises_bad_context():
    agent, client = _agent([])

    for broken in (
        "not a mapping",
        _request(findings=[]),
        _request(files=[]),
        _request(files=None),
    ):
        with pytest.raises(RemediationDraftError) as boom:
            asyncio.run(agent.draft(broken))  # type: ignore[arg-type]
        assert boom.value.reason == "bad_context"

    assert client.requests == [], "bad context must be refused before any network call"


# ---------------------------------------------------------------------------
# Row 11: transport parity
# ---------------------------------------------------------------------------


def test_transport_fault_one_retry_then_raise():
    agent, client = _agent([ConnectionError("connection refused"), ConnectionError("again")])

    with pytest.raises(RemediationDraftError) as boom:
        asyncio.run(agent.draft(_request()))

    assert boom.value.reason == "transport"
    assert len(client.requests) == 2


# ---------------------------------------------------------------------------
# Prompt rendering determinism (no DB)
# ---------------------------------------------------------------------------


def test_render_security_prompt_is_deterministic_and_complete():
    request = _request()
    rendered = render_security_prompt(request)

    assert rendered == render_security_prompt(dict(request))
    assert "== SECURITY FINDINGS (1) ==" in rendered
    assert "[trivy|AWS-0026|HIGH|main.tf:1]" in rendered
    assert FINDING["message"] in rendered
    assert "== CURRENT FILE CONTENTS ==" in rendered
    assert "aws_s3_bucket" in rendered
