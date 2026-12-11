# SPDX-License-Identifier: MPL-2.0
"""T4 — GET /api/workflow/{session_id}/diagram endpoint contract.

Style copied from ``tests/unit/test_diagram_task_wiring.py`` (asyncio_mode=auto,
unittest.mock, ExitStack stub helpers, direct function invocation).

Covers plan §7 backend items:
  - pending (no metadata stamp)  -> status:"pending", no xml;
  - ready (mocked download)      -> xml passthrough + artifact_key, FIXED path;
  - error stamp                  -> error surfaced, no download attempted;
  - MinIO miss on ready          -> downgraded to status:"error";
  - metadata coercion            -> dict | JSON string | bytes all parse;
  - other-user session           -> 403 FORBIDDEN;
  - unknown session              -> 404 SESSION_NOT_FOUND.
"""

import contextlib
import json
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import routers.workflow as workflow_router
from modules.workflow_engine.exceptions import SessionNotFoundError

SID = "diag-sess-t4"
USER_ID = "user-diag-t4"
DIAGRAM_XML = "<mxGraphModel><root><mxCell id='0'/></root></mxGraphModel>"
ARTIFACT_KEY = f"artifacts/diagrams/{SID}/design.drawio"
OBJECT_NAME = f"diagrams/{SID}/design.drawio"


class FakeSession:
    user_id = USER_ID

    def to_dict(self) -> Dict[str, Any]:
        return {"id": SID, "state": "HUMAN_REVIEW", "user_id": USER_ID}


@contextlib.contextmanager
def stubbed_diagram_deps(
    job: Optional[Dict[str, Any]] = None, owner_id: str = USER_ID
) -> Iterator[SimpleNamespace]:
    session = FakeSession()
    session.user_id = owner_id

    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)

    minio = MagicMock(name="minio_client")
    minio.download_artifact = AsyncMock(return_value=DIAGRAM_XML.encode("utf-8"))

    session_manager = MagicMock(name="session_manager")
    session_manager.get_session = AsyncMock(return_value=session)

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(workflow_router, "session_manager", session_manager)
        )
        stack.enter_context(patch("app_factory.db_provider", provider))
        stack.enter_context(
            patch("modules.artifact_store.minio_client.minio_client", minio)
        )
        yield SimpleNamespace(provider=provider, minio=minio)


async def get_diagram(session_id: str = SID) -> Dict[str, Any]:
    return await workflow_router.get_diagram(session_id=session_id, user={"uid": USER_ID})


class TestGetDiagramEndpoint:
    async def test_no_metadata_stamp_is_pending_without_xml(self):
        with stubbed_diagram_deps(job={"id": SID, "metadata": {}}) as deps:
            response = await get_diagram()
        assert response["success"] is True
        data = response["data"]
        assert data["status"] == "pending"
        assert data["artifact_key"] is None
        assert data["error"] is None
        assert "xml" not in data
        deps.minio.download_artifact.assert_not_awaited()

    async def test_missing_job_is_pending(self):
        with stubbed_diagram_deps(job=None):
            response = await get_diagram()
        assert response["data"]["status"] == "pending"
        assert "xml" not in response["data"]

    async def test_ready_returns_xml_and_artifact_key_via_fixed_path(self):
        job = {
            "id": SID,
            "metadata": {"diagram_status": "ready", "diagram_artifact_key": ARTIFACT_KEY},
        }
        with stubbed_diagram_deps(job=job) as deps:
            response = await get_diagram()
        from config.storage_config import storage_config

        data = response["data"]
        assert data["status"] == "ready"
        assert data["xml"] == DIAGRAM_XML
        assert data["artifact_key"] == ARTIFACT_KEY
        assert data["error"] is None
        kwargs = deps.minio.download_artifact.await_args.kwargs
        assert kwargs["bucket_name"] == storage_config.MINIO_ARTIFACTS_BUCKET
        # Fixed object path — never a client-supplied key.
        assert kwargs["object_name"] == OBJECT_NAME

    async def test_error_stamp_surfaces_error_without_download(self):
        job = {
            "id": SID,
            "metadata": {
                "diagram_status": "error",
                "diagram_error": "sidecar unreachable",
            },
        }
        with stubbed_diagram_deps(job=job) as deps:
            response = await get_diagram()
        data = response["data"]
        assert data["status"] == "error"
        assert data["error"] == "sidecar unreachable"
        assert "xml" not in data
        deps.minio.download_artifact.assert_not_awaited()

    async def test_minio_miss_on_ready_downgrades_to_error(self):
        job = {
            "id": SID,
            "metadata": {"diagram_status": "ready", "diagram_artifact_key": ARTIFACT_KEY},
        }
        with stubbed_diagram_deps(job=job) as deps:
            deps.minio.download_artifact = AsyncMock(
                side_effect=RuntimeError("no such object")
            )
            response = await get_diagram()
        data = response["data"]
        assert data["status"] == "error"
        assert data["error"] == "artifact missing"
        assert "xml" not in data

    @pytest.mark.parametrize(
        "encoded_metadata",
        [
            pytest.param(
                json.dumps({"diagram_status": "ready", "diagram_artifact_key": ARTIFACT_KEY}),
                id="json-string",
            ),
            pytest.param(
                json.dumps(
                    {"diagram_status": "ready", "diagram_artifact_key": ARTIFACT_KEY}
                ).encode("utf-8"),
                id="bytes",
            ),
            pytest.param(
                {"diagram_status": "ready", "diagram_artifact_key": ARTIFACT_KEY},
                id="dict",
            ),
        ],
    )
    async def test_metadata_coercion_dict_string_bytes(self, encoded_metadata):
        job = {"id": SID, "metadata": encoded_metadata}
        with stubbed_diagram_deps(job=job):
            response = await get_diagram()
        data = response["data"]
        assert data["status"] == "ready"
        assert data["xml"] == DIAGRAM_XML
        assert data["artifact_key"] == ARTIFACT_KEY

    async def test_garbage_metadata_string_falls_back_to_pending(self):
        job = {"id": SID, "metadata": "not-json{{{"}
        with stubbed_diagram_deps(job=job):
            response = await get_diagram()
        assert response["data"]["status"] == "pending"

    async def test_non_owner_gets_403(self):
        with stubbed_diagram_deps(owner_id="someone-else"):
            with pytest.raises(Exception) as excinfo:
                await get_diagram()
        from fastapi import HTTPException

        assert isinstance(excinfo.value, HTTPException)
        assert excinfo.value.status_code == 403

    async def test_unknown_session_gets_404(self):
        with stubbed_diagram_deps(job={"id": SID, "metadata": {}}) as deps:
            deps.provider.get_session = None  # noqa: F841 (clarity only)
            with patch.object(
                workflow_router.session_manager,
                "get_session",
                AsyncMock(side_effect=SessionNotFoundError("missing")),
            ):
                with pytest.raises(Exception) as excinfo:
                    await get_diagram()
        from fastapi import HTTPException

        assert isinstance(excinfo.value, HTTPException)
        assert excinfo.value.status_code == 404
