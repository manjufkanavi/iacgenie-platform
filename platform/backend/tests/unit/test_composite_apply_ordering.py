# SPDX-License-Identifier: MPL-2.0
"""Card P2.1 item 6 (AgenticPipeline surface): spec-derived tool acceptance +
APPLY -> inventory-from-tfstate -> CONFIGURE -> VERIFY auto-ordering.

Follows the ``tests/unit/test_cm_stage_agent.py`` harness (FakeCmAdapter /
FakeRunner / RecordingBroadcaster, through ``AgenticPipeline`` itself) with the
tfstate fixture (applied workspace, ``web_instances`` output). NO docker.

Covered:
  * composite spec + election "none" -> APPLY routes to CONFIGURE (spec wins);
    converge binds the SPEC-derived tool ("ansible"); tfstate inventory hosts
    reach update_binding; launch_inline_run(kind="converge") fires; success
    walks VERIFY -> COMPLETE.
  * flat spec + election ansible -> CONFIGURE (fallback preserved).
  * flat spec + election none -> COMPLETE (zero-diff).
  * generated-playbook provisioning: workspace ``cm/<id>/site.yml`` content
    lands in the binding ``config.playbook_content``.
"""

import json
import sys
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))

from agents.apply_agent import ApplyAgent  # noqa: E402
from agents import cm_stage_agent  # noqa: E402
from models.iac_state import IaCState  # noqa: E402
from models.pipeline_phases import PipelinePhase  # noqa: E402
from pipeline.pipeline_engine import AgenticPipeline  # noqa: E402
from services import cm_inventory  # noqa: E402
from services import cm_runner  # noqa: E402
from services import cm_stages  # noqa: E402
from tests.unit.test_cm_stage_agent import (  # noqa: E402
    PROJECT,
    SESSION,
    TFSTATE,
    FakeCmAdapter,
    FakeRunner,
    RecordingBroadcaster,
    applied_workspace,
)

COMPOSITE_SPEC = {
    "resources": [{"type": "aws_instance", "name": "web"}],
    "components": [
        {"id": "infra", "tool": "opentofu", "resources": ["web"]},
        {"id": "webcfg", "tool": "ansible"},
    ],
}
FLAT_SPEC = {"resources": [{"type": "aws_instance", "name": "web"}]}


class NullRepository:
    def save_state(self, state: IaCState) -> bool:
        return True


def build_pipeline(monkeypatch, adapter, tmp_path, *, spec, cm_tool, workspace=None):
    workspace = workspace or applied_workspace(tmp_path)
    (tmp_path / "tfplan").write_text("saved plan", encoding="utf-8")

    monkeypatch.setattr(ApplyAgent, "_is_plan_approved", lambda self: True)

    async def no_drift(self: ApplyAgent) -> bool:
        return True

    async def applied(self: ApplyAgent) -> Dict[str, Any]:
        return {"success": True, "output": "Apply complete! 1 added, 0 changed."}

    monkeypatch.setattr(ApplyAgent, "_check_for_drift", no_drift)
    monkeypatch.setattr(ApplyAgent, "_execute_apply", applied)
    monkeypatch.setattr(
        cm_runner, "execute_cm_run", FakeRunner(adapter, status=cm_runner.STATUS_SUCCEEDED)
    )
    monkeypatch.setattr(
        cm_stage_agent, "_resolve_broadcaster", lambda: RecordingBroadcaster()
    )

    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.state_repository = NullRepository()  # type: ignore[assignment]
    pipeline.current_agent = None
    pipeline.running = False
    pipeline.phase_handlers = AgenticPipeline._initialize_phase_handlers(pipeline)
    pipeline.state = IaCState(
        user_request="stand up a web tier with config",
        session_id=SESSION,
        project_id=PROJECT,
        cm_tool=cm_tool,
        refined_spec=json.dumps(spec) if spec is not None else None,
        work_dir=str(workspace),
        current_phase=PipelinePhase.APPLY,
    )
    return pipeline


from typing import Dict  # noqa: E402  (used by the nested annotation above)


async def test_composite_spec_wins_over_none_election(
    monkeypatch, tmp_path: Path
) -> None:
    adapter = FakeCmAdapter()
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: adapter)
    pipeline = build_pipeline(monkeypatch, adapter, tmp_path, spec=COMPOSITE_SPEC, cm_tool="none")

    result = await pipeline._execute_current_phase()

    assert result["success"] is True
    assert pipeline.state.current_phase == PipelinePhase.COMPLETE
    # APPLY -> CONFIGURE happened despite election "none" (spec wins).
    ordered = sorted(adapter.runs.values(), key=lambda row: row["created_at"])
    assert [row["kind"] for row in ordered] == ["converge", "verify"]
    # The binding carries the SPEC-derived tool and the tfstate inventory.
    assert len(adapter.bindings) == 1
    binding = next(iter(adapter.bindings.values()))
    assert binding["cm_type"] == "ansible"
    hosts = (binding.get("inventory") or {}).get("hosts") or []
    assert hosts, "tfstate outputs must reach update_binding as hosts"
    assert any("52.0.0.1" in str(h) for h in hosts)


async def test_flat_spec_falls_back_to_election(monkeypatch, tmp_path: Path) -> None:
    adapter = FakeCmAdapter()
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: adapter)
    pipeline = build_pipeline(monkeypatch, adapter, tmp_path, spec=FLAT_SPEC, cm_tool="ansible")

    result = await pipeline._execute_current_phase()

    assert result["success"] is True
    assert pipeline.state.current_phase == PipelinePhase.COMPLETE
    ordered = sorted(adapter.runs.values(), key=lambda row: row["created_at"])
    assert [row["kind"] for row in ordered] == ["converge", "verify"]
    binding = next(iter(adapter.bindings.values()))
    assert binding["cm_type"] == "ansible"


async def test_flat_spec_none_election_completes_directly(monkeypatch, tmp_path: Path) -> None:
    """Zero-diff: no CM anywhere -> APPLY straight to COMPLETE."""
    adapter = FakeCmAdapter()
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: adapter)
    pipeline = build_pipeline(monkeypatch, adapter, tmp_path, spec=FLAT_SPEC, cm_tool="none")

    result = await pipeline._execute_current_phase()

    assert result["success"] is True
    assert pipeline.state.current_phase == PipelinePhase.COMPLETE
    assert adapter.runs == {}
    assert adapter.bindings == {}


async def test_generated_playbook_is_provisioned_onto_binding(
    monkeypatch, tmp_path: Path
) -> None:
    adapter = FakeCmAdapter()
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: adapter)
    workspace = applied_workspace(tmp_path)
    ns_dir = workspace / "cm" / "webcfg"
    ns_dir.mkdir(parents=True)
    playbook = "---\n- hosts: all\n  tasks:\n    - name: marker\n      debug:\n        msg: hi\n"
    (ns_dir / "site.yml").write_text(playbook, encoding="utf-8")

    pipeline = build_pipeline(
        monkeypatch, adapter, tmp_path, spec=COMPOSITE_SPEC, cm_tool="none",
        workspace=workspace,
    )
    result = await pipeline._execute_current_phase()

    assert result["success"] is True
    binding = next(iter(adapter.bindings.values()))
    config = binding.get("config") or {}
    assert config.get("playbook") == "site.yml"
    assert config.get("playbook_content") == playbook


async def test_missing_generated_files_keep_binding_source(
    monkeypatch, tmp_path: Path
) -> None:
    adapter = FakeCmAdapter()
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: adapter)
    workspace = applied_workspace(tmp_path)  # NO cm/<id>/ files at all

    pipeline = build_pipeline(
        monkeypatch, adapter, tmp_path, spec=COMPOSITE_SPEC, cm_tool="none",
        workspace=workspace,
    )
    result = await pipeline._execute_current_phase()

    assert result["success"] is True
    binding = next(iter(adapter.bindings.values()))
    config = binding.get("config") or {}
    # Honest fallback: the binding's own source semantics remain, no fabrication.
    assert "playbook_content" not in config
