# SPDX-License-Identifier: MPL-2.0
"""WS phase-snapshot contract: session_info frame for EVERY session state.

Style copied from ``tests/unit/test_diagram_route.py`` (asyncio_mode=auto,
unittest.mock, ExitStack stub helpers, direct function invocation).

Fix under test: ``workflow_websocket`` used to send ``session_info`` ONLY when
the session was NOT in an active state, so a client reattaching (page reload)
to a session parked at ``human_review`` never learned the current phase and its
review UI stayed hidden. The handler now sends an unconditional snapshot frame
BEFORE subscribing to any live broadcast channel.
"""

import contextlib
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import WebSocket, WebSocketDisconnect

import routers.workflow as workflow_router
from modules.workflow_engine.state_machine import SessionState

SID = "ws-sess-t0307"
USER_ID = "user-ws-t0307"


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
    session_status: Any = SessionState.HUMAN_REVIEW,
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


def first_session_info(ws: FakeWebSocket) -> Dict[str, Any]:
    for frame in ws.sent:
        if frame.get("type") == "session_info":
            return frame
    raise AssertionError(f"no session_info frame in {ws.sent}")


class TestWsSessionInfoSnapshot:
    async def test_active_human_review_session_gets_snapshot_frame(self):
        job = {
            "id": SID,
            "status": "human_review",
            "metadata": {
                "diagram_status": "ready",
                "diagram_artifact_key": f"artifacts/diagrams/{SID}/design.drawio",
            },
        }
        with stubbed_ws_deps(job=job):
            ws = await run_ws()

        frame = first_session_info(ws)
        assert frame["session_id"] == SID
        data = frame["data"]
        assert data["active"] is True
        assert data["status"] == "human_review"
        assert data["diagram_status"] == "ready"
        assert data["diagram_artifact_key"] == f"artifacts/diagrams/{SID}/design.drawio"
        # Snapshot must be the FIRST frame — it precedes every live frame.
        assert ws.sent[0] is frame

    async def test_terminal_session_still_reports_inactive(self):
        with stubbed_ws_deps(job=None, session_status=SessionState.COMPLETED):
            ws = await run_ws()

        frame = first_session_info(ws)
        data = frame["data"]
        assert data["active"] is False
        assert data["status"] == "completed"
        assert "diagram_status" not in data

    async def test_fresh_pending_session_active_without_diagram_keys(self):
        with stubbed_ws_deps(job=None, session_status="pending"):
            ws = await run_ws()

        frame = first_session_info(ws)
        data = frame["data"]
        assert data["active"] is True
        assert data["status"] == "pending"
        assert "diagram_status" not in data

    async def test_metadata_json_string_coerced(self):
        job = {
            "id": SID,
            "status": "human_review",
            "metadata": '{"diagram_status": "error", "diagram_error": "sidecar down"}',
        }
        with stubbed_ws_deps(job=job):
            ws = await run_ws()

        data = first_session_info(ws)["data"]
        assert data["diagram_status"] == "error"

    async def test_snapshot_precedes_subscription(self):
        with stubbed_ws_deps(job=None, session_status=SessionState.HUMAN_REVIEW) as stubbed:
            ws = await run_ws()

        assert stubbed.broadcast.subscribe.call_count >= 1
        # The snapshot occupies index 0 of the sent list: nothing was pushed
        # between accepting the socket and sending the snapshot.
        assert ws.sent[0]["type"] == "session_info"
        assert ws.accepted is True
