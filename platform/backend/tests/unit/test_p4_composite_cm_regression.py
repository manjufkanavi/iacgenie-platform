# SPDX-License-Identifier: MPL-2.0
"""Card P4 QA/regression (t_6a0e0d11): composite/CM regression fences.

The security-stage campaign (P0-P3) added a `security` stage to the OpenTofu
rail. This suite fences the regressions that campaign could plausibly have
caused WITHOUT re-testing behaviour it did not touch:

  * the session security scan can ONLY fire from the tofu router - never from
    a configuration-management module (call-site census + source-text checks);
  * routers/cm.py carries ZERO security references (the CM lane stayed clean);
  * the security route is registered only on the tofu router;
  * the scan service signature is workspace-scoped and spec-shape agnostic, so
    legacy (non-composite) sessions are gated identically to composite ones;
  * cm_sim_profiles.apply_guard's operation vocabulary and mutation gating are
    unchanged by the campaign (converge stays gated on a mutating profile);
  * the CM inventory-mode contract constants are unchanged;
  * tfstate output extraction still reads applied state and answers {} honestly;
  * legacy flat specs project to a single infra/opentofu component (never
    composite, no CM tool), while composite specs resolve their CM tool with
    the documented election fallback;
  * chef look modes remain an InsSpec profile preflight - never masquerading
    as a converged apply - and the honesty DOCTRINE strings in the sources
    cannot be silently edited away.

Pure python: no docker, no database, no network. Run with::

    cd platform/backend && env -u PYTHONPATH .venv/bin/python \\
        -m pytest tests/unit/test_p4_composite_cm_regression.py -q
"""

import inspect
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Set

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import cm_inventory  # noqa: E402
from services import cm_runner  # noqa: E402
from services.cm_sim_profiles import (  # noqa: E402
    LOOK_OPERATIONS,
    MUTATING_OPERATIONS,
    CmSimPolicy,
    SimPolicyRefused,
    apply_guard,
)
from services.gates.session_scan import run_session_security_scan  # noqa: E402
from services.spec_components import (  # noqa: E402
    is_composite_spec,
    legacy_projection,
    normalize_spec,
    primary_cm_component_id,
    resolve_cm_tool,
)

#: Directories never scanned for production call sites.
_EXCLUDED_DIR_NAMES = {"tests", "__pycache__", ".venv"}


def _backend_py_files() -> List[Path]:
    """Every production .py file under platform/backend (tests excluded)."""
    out: List[Path] = []
    for path in BACKEND_ROOT.rglob("*.py"):
        if any(part in _EXCLUDED_DIR_NAMES for part in path.relative_to(BACKEND_ROOT).parts):
            continue
        out.append(path)
    return out


# ---------------------------------------------------------------------------
# 1-3. Security-stage isolation: the scan lives in the tofu lane ONLY
# ---------------------------------------------------------------------------


def test_security_scan_production_callers_are_tofu_router_only():
    """Fence: run_session_security_scan must NEVER be reachable from a CM module.

    The P0-P3 campaign wired the scan into routers/tofu.py. If any other
    production module (notably anything in the CM lane) starts importing or
    calling it, the security stage would fire outside its reviewed blast
    radius. Census of call sites proves the wiring is exactly two files: the
    service itself and the tofu router.
    """
    hits: Set[str] = set()
    for path in _backend_py_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "run_session_security_scan" in text:
            hits.add(str(path.relative_to(BACKEND_ROOT)))
    assert hits == {"services/gates/session_scan.py", "routers/tofu.py"}


def test_cm_router_has_zero_security_references():
    """Fence: the P1b security campaign did not leak into the CM lane.

    routers/cm.py must contain NO occurrence of 'security' (case-insensitive)
    and no reference to the scan service. Verified at card time: grep count 0.
    """
    source = (BACKEND_ROOT / "routers" / "cm.py").read_text(encoding="utf-8")
    assert "security" not in source.lower()
    assert "session_scan" not in source


def test_security_route_registered_only_on_tofu_router():
    """Fence: the POST /{session_id}/security route exists on ONE router only.

    A duplicate registration on another router would fork the verdict
    semantics (blocking disclosure, plan-gate mirroring) reviewed in P1b.

    CORRECTION vs the card brief: two OTHER routers legitimately mention
    "security" in route-ish text - auth.py carries a settings URL string
    ("/settings/security") and remediation.py owns an unrelated
    "/proposals/security-fixes" route. What must be UNIQUE to tofu.py is a
    route decorator whose path ends in the bare ``/security`` segment (the
    session-scoped scan endpoint); that census below pins exactly that.
    """
    import re as _re

    decorator_path = _re.compile(
        r'@router\.(?:post|get|put|patch|delete)\(\s*"([^"]*)"'
    )
    matches: Set[str] = set()
    for path in sorted((BACKEND_ROOT / "routers").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for route_path in decorator_path.findall(text):
            if route_path.rstrip("/").endswith("/security"):
                matches.add(path.name)
    assert matches == {"tofu.py"}
    tofu_source = (BACKEND_ROOT / "routers" / "tofu.py").read_text(encoding="utf-8")
    assert '"/{session_id}/security"' in tofu_source


# ---------------------------------------------------------------------------
# 4. Scan signature: workspace-scoped, spec-shape agnostic
# ---------------------------------------------------------------------------


def test_scan_service_signature_is_workspace_scoped():
    """Fence: security gating cannot branch on spec shape or components.

    The scan takes the session WORKSPACE PATH (plus keyword-only tool-config
    knobs: allow_local / scanner timeouts / cache toggle). It has no parameter
    for specs, components or CM tools, so a legacy flat spec and a composite
    spec receive byte-identical security treatment. If a future edit threads
    spec awareness into the scan, this test fails loudly.

    CORRECTION vs the card brief: the signature is not literally ONE parameter
    - the keyword-only config knobs exist. The property fenced here is that
    every parameter is workspace/tool-config scoped, never spec-scoped.
    """
    params = inspect.signature(run_session_security_scan).parameters
    names = list(params)
    assert names == [
        "workspace_path",
        "allow_local",
        "trivy_timeout",
        "checkov_timeout",
        "use_cache",
    ]
    # workspace_path is the single positional input; the rest are keyword-only.
    assert params["workspace_path"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    for name in ("allow_local", "trivy_timeout", "checkov_timeout", "use_cache"):
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
    # Nothing spec-shaped may creep in.
    lowered = " ".join(names).lower()
    for forbidden in ("spec", "component", "cm_tool", "composite"):
        assert forbidden not in lowered


# ---------------------------------------------------------------------------
# 5. apply_guard vocabulary + mutation gating unchanged
# ---------------------------------------------------------------------------


def _policy(profile: str, *, enabled: bool = True) -> CmSimPolicy:
    return CmSimPolicy(
        project_id="proj-p4",
        cm_tool="ansible",
        enabled=enabled,
        profile=profile,
    )


def test_apply_guard_operation_vocabulary_unchanged():
    """Fence: the sim-policy guard vocabulary survived the security campaign.

    converge remains the ONLY mutating operation; verify/preview the only
    look operations; unknown verbs are refused (an unrecognised verb is an
    unbounded verb). Converge stays gated on a MUTATING profile: tfstate-mirror
    and plan-only refuse it, container-native allows it plus both look ops.
    The 'mutation budget' check is the PROFILE_INFO[profile]['mutates'] flag -
    fully decidable from a bare dataclass, no extra state needed.
    """
    assert MUTATING_OPERATIONS == frozenset({"converge"})
    assert LOOK_OPERATIONS == frozenset({"verify", "preview"})

    # Converge is refused on the non-mutating profiles.
    for profile in ("tfstate-mirror", "plan-only"):
        with pytest.raises(SimPolicyRefused):
            apply_guard("sess-1", _policy(profile), "converge")

    # container-native is the one mutating profile.
    assert apply_guard("sess-1", _policy("container-native"), "converge") is None
    assert apply_guard("sess-1", _policy("container-native"), "verify") is None
    assert apply_guard("sess-1", _policy("container-native"), "preview") is None

    # Unknown operation: refused fail-closed, on ANY profile.
    for profile in ("container-native", "tfstate-mirror"):
        with pytest.raises(SimPolicyRefused):
            apply_guard("sess-1", _policy(profile), "teleport")

    # Guard-order sanity: disabled master switch and unknown profiles also refuse.
    with pytest.raises(SimPolicyRefused):
        apply_guard("sess-1", _policy("container-native", enabled=False), "verify")
    with pytest.raises(SimPolicyRefused):
        apply_guard("sess-1", _policy("quantum-mirror"), "verify")


# ---------------------------------------------------------------------------
# 6. Inventory-mode contract constants unchanged
# ---------------------------------------------------------------------------


def test_inventory_contract_constants_unchanged():
    """Fence: the CM inventory-mode contract predates and outlives P0-P3.

    The composite journey feeds the CM lane from tofu_outputs by default; a
    silent rename/removal of these constants would break the aws+ansible and
    gcp+chef journeys. routers/cm.py imports cleanly in unit context (same
    strategy as tests/unit/test_cm_api.py), so pin via a real import.
    """
    import routers.cm as cm_router

    assert cm_router.INVENTORY_MODES == ("tofu_outputs", "manual")
    assert cm_router.DEFAULT_INVENTORY_MODE == "tofu_outputs"


# ---------------------------------------------------------------------------
# 7. tfstate output extraction smoke (full coverage: test_cm_inventory.py)
# ---------------------------------------------------------------------------


def test_extract_outputs_reads_applied_tfstate(tmp_path: Path):
    """Fence: the apply -> CM-inventory handoff still reads applied state.

    Minimal smoke only (the exhaustive dishonest-input matrix lives in
    tests/unit/test_cm_inventory.py): an applied terraform.tfstate with node-like
    outputs yields a non-empty inventory; a missing state file answers {} (the
    honest "nothing to inventory"), never raises.
    """
    state: Dict[str, Any] = {
        "version": 4,
        "terraform_version": "1.9.0",
        "outputs": {
            "web_instances": {
                "value": [
                    {"id": "i-0aaa", "public_ip": "52.10.0.10", "tags": {"Name": "web-1"}}
                ],
                "type": ["tuple", [["map", "string"]]],
            }
        },
    }
    (tmp_path / "terraform.tfstate").write_text(json.dumps(state), encoding="utf-8")

    inventory = cm_inventory.extract_outputs(tmp_path)
    assert isinstance(inventory, dict)
    assert inventory  # non-empty: outputs block recovered from applied state
    assert "web_instances" in inventory

    empty_dir = tmp_path / "no-state-here"
    empty_dir.mkdir()
    assert cm_inventory.extract_outputs(empty_dir) == {}


# ---------------------------------------------------------------------------
# 8-9. Legacy vs composite spec projection + CM tool resolution
# ---------------------------------------------------------------------------


def test_legacy_flat_spec_projects_single_infra_component():
    """Fence: a legacy flat spec stays SINGLE-RAIL after composite normalization.

    A dict with marker keys but no components[] wraps to exactly one
    infra/opentofu component - never composite, no CM tool resolvable. The
    legacy projection is an unchanged copy so the HCL-only prompt pipeline
    keeps seeing exactly what it saw pre-composite.
    """
    legacy: Dict[str, Any] = {"provider": "aws", "resources": ["aws_s3_bucket.web"]}

    normalized = normalize_spec(legacy)
    assert normalized["components"] == [
        {"id": "infra", "tool": "opentofu", "resources": ["aws_s3_bucket.web"]}
    ]
    assert is_composite_spec(legacy) is False
    assert resolve_cm_tool(legacy) == "none"
    assert legacy_projection(legacy) == dict(legacy)


def test_composite_journey_tool_resolution():
    """Fence: each journey's CM tool resolves deterministically.

    aws+ansible -> ansible (first CM component wins); gcp+chef -> chef;
    azure opentofu-only with NO election -> 'none' (single-rail journey: no CM
    row forms). Also pins the DOCUMENTED election fallback: an opentofu-only
    spec consults the project election, so resolve_cm_tool(azure_spec,
    'ansible') == 'ansible' - the fallback contract must not drift silently.
    """
    aws_ansible: Dict[str, Any] = {
        "components": [
            {"id": "infra", "tool": "opentofu", "resources": ["aws_s3_bucket.web"]},
            {"id": "cfg", "tool": "ansible", "intent": "harden web servers"},
        ]
    }
    assert is_composite_spec(aws_ansible) is True
    assert resolve_cm_tool(aws_ansible) == "ansible"
    assert primary_cm_component_id(aws_ansible, "ansible") == "cfg"

    gcp_chef: Dict[str, Any] = {
        "components": [
            {"id": "infra", "tool": "opentofu", "resources": ["google_storage_bucket.b"]},
            {"id": "cfg-chef", "tool": "chef", "intent": "preflight profiles"},
        ]
    }
    assert resolve_cm_tool(gcp_chef) == "chef"
    assert primary_cm_component_id(gcp_chef, "chef") == "cfg-chef"

    azure_only: Dict[str, Any] = {
        "components": [
            {"id": "infra", "tool": "opentofu", "resources": ["azurerm_resource_group.rg"]}
        ]
    }
    assert is_composite_spec(azure_only) is False
    assert resolve_cm_tool(azure_only) == "none"
    assert primary_cm_component_id(azure_only, "ansible") is None
    # Documented fallback: election consulted when the spec carries no CM tool.
    assert resolve_cm_tool(azure_only, "ansible") == "ansible"
    # An unsupported election collapses to "none", never guessed silently.
    assert resolve_cm_tool(azure_only, "cfengine") == "none"


# ---------------------------------------------------------------------------
# 10-11. Chef honesty: argv matrix + doctrine strings
# ---------------------------------------------------------------------------


def test_chef_look_vector_matrix_is_inspec_preflight():
    """Fence: chef look modes NEVER masquerade as a converged apply.

    Every look mode (verify/dry-run/preview) builds the InsSpec profile
    preflight vector; '--noop' (puppet's fiction) and 'chef-client' (the real
    mutate) must never appear in a chef look argv.
    """
    for mode in ("verify", "dry-run", "preview"):
        argv = cm_runner.build_argv("chef", mode, Path("."))
        assert argv == ["inspec", "exec", "profiles"]
        assert "--noop" not in argv
        assert "chef-client" not in argv


def test_chef_honesty_doctrine_pinned_in_source():
    """Fence: the user-facing-wording guards cannot be silently edited away.

    The run KIND is named dry-run in the schema (POST /api/cm/{pid}/dry-run);
    the doctrine forbids PRESENTING that run as a simulated apply. These
    strings live in three places and carry the honesty language:
      * cm_runner._LOOK_ARGV chef comment ('Callers must never ... simulated
        apply');
      * cm_runner.build_argv CHEF CAVEAT ('InsSpec PROFILE PREFLIGHT', 'do not
        soften');
      * routers/cm.py chef note ('chef previews are InsSpec profile preflights
        (chef has no native noop)').
    If a review softens any of them, this test fails.
    """
    runner_src = (BACKEND_ROOT / "services" / "cm_runner.py").read_text(encoding="utf-8")
    assert "Callers must never" in runner_src
    assert "simulated apply" in runner_src
    assert "InsSpec PROFILE PREFLIGHT" in runner_src
    assert "do not soften" in runner_src

    cm_src = (BACKEND_ROOT / "routers" / "cm.py").read_text(encoding="utf-8")
    assert "chef previews are" in cm_src
    assert "InsSpec profile preflights (chef has no native noop)" in cm_src
