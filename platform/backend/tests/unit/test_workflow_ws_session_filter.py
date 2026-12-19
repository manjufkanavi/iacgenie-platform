# SPDX-License-Identifier: MPL-2.0
"""WS cross-session leak guard: per-session sockets must never receive
another session's frames.

Observed defect (live E2E, 2026-12-19): a generation client parked in
CLARIFY was torn down by a phantom "Generation Failed / exit_5" screen —
an UNRELATED cm_verify run failed and its SESSION_FAILED frame travelled
the ``workflow:global`` channel straight into this client's socket, because
``workflow_websocket`` subscribes its forwarder to the global channel AND
forwards every payload unfiltered. Every WorkflowEvent carries
``session_id``; the forwarder must drop mismatched frames (session-less
platform frames still pass). Style copied from
``tests/unit/test_workflow_ws_session_info.py``.
"""

import contextlib
import json
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import WebSocket, WebSocketDisconnect

import routers.workflow as workflow_router
from modules.workflow_engine.state_machine import SessionState

SID = "ws-sess-filter-1"
FOREIGN_SID = "cm-run-7d2ff453"
USER_ID = "user-ws-filter-1"


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.accepted = False
        self.closed = False

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, payload: Dict[str, Any]) -> None:
        self.sent.append(payload)

    async def send_text(self, payload: str) -> None:
        self.sent.append({"raw": payload})

    async def receive_json(self) -> Any:
        raise WebSocketDisconnect(code=1000)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True


def make_session(status: Any) -> SimpleNamespace:
    return SimpleNamespace(user_id=USER_ID, status=status, error_message=None)


@contextlib.contextmanager
def stubbed_ws_deps(
    job: Optional[Dict[str, Any]] = None,
    session_status: Any = SessionState.CLARIFY,
) -> Iterator[SimpleNamespace]:
    session = make_session(session_status)
    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)
    broadcast = MagicMock(name="global_broadcast")
    broadcast.subscribe = MagicMock()
    broadcast.unsubscribe = MagicMock()
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(
                workflow_router, "_verify_ws_token", AsyncMock(return_value={"uid": USER_ID})
            )
        )
        stack.enter_context(
            patch.object(workflow_router.session_manager, "get_session", AsyncMock(return_value=session))
        )
        stack.enter_context(patch("app_factory.db_provider", provider))
        stack.enter_context(patch("main.global_broadcast", broadcast))
        yield SimpleNamespace(provider=provider, broadcast=broadcast)


async def run_ws() -> FakeWebSocket:
    ws = FakeWebSocket()
    await workflow_router.workflow_websocket(websocket=ws, session_id=SID)  # type: ignore[arg-type]
    return ws


def captured_forwarders(stubs: SimpleNamespace) -> List[Any]:
    """Every callback registered via broadcast.subscribe(channel, cb)."""
    return [call.args[1] for call in stubs.broadcast.subscribe.call_args_list]


class TestWsSessionFilter:
    async def test_foreign_session_frame_is_dropped(self):
        with stubbed_ws_deps(job=None) as stubs:
            ws = await run_ws()
            forward = captured_forwarders(stubs)[0]
            foreign = json.dumps(
                {
                    "type": "session_failed",
                    "session_id": FOREIGN_SID,
                    "data": {"exit_code": 5, "error": "cm verify failed"},
                }
            )
            await forward("workflow:global", foreign)

        raws = [f["raw"] for f in ws.sent if "raw" in f]
        assert foreign not in raws, "another session's SESSION_FAILED leaked into this client"

    async def test_own_session_frame_still_forwards(self):
        with stubbed_ws_deps(job=None) as stubs:
            ws = await run_ws()
            forward = captured_forwarders(stubs)[0]
            own = json.dumps(
                {"type": "clarify_question", "session_id": SID, "data": {"question": "Which sizing?"}}
            )
            await forward(f"workflow:{SID}", own)

        raws = [f["raw"] for f in ws.sent if "raw" in f]
        assert own in raws

    async def test_session_less_platform_frame_still_forwards(self):
        with stubbed_ws_deps(job=None) as stubs:
            ws = await run_ws()
            forward = captured_forwarders(stubs)[0]
            platform = json.dumps({"type": "model_health", "data": {"ok": True}})
            await forward("workflow:global", platform)

        raws = [f["raw"] for f in ws.sent if "raw" in f]
        assert platform in raws

    async def test_malformed_payload_does_not_crash_forwarder(self):
        with stubbed_ws_deps(job=None) as stubs:
            ws = await run_ws()
            forward = captured_forwarders(stubs)[0]
            await forward("workflow:global", "not-json{{{")

        raws = [f["raw"] for f in ws.sent if "raw" in f]
        # Unparseable payloads carry no session_id — conservative: forward
        # them (legacy behaviour); the assertion that matters is NO exception.
        assert "not-json{{{" in raws