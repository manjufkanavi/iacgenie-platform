# SPDX-License-Identifier: MPL-2.0
"""Card P2.1 item 1: pure decision matrix for resolve_cm_tool / is_composite_spec.

Both functions live in services/spec_components.py and must be total (never
raise) and deterministic. The contract: the APPROVED SPEC wins; the project
election is the FALLBACK consulted only when the spec carries no CM component.
"""

import json
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))

from services.spec_components import is_composite_spec, resolve_cm_tool  # noqa: E402


def composite(*tools):
    """Spec spanning infra + the given CM tools (first CM wins ordering)."""
    return {
        "resources": [{"type": "aws_s3_bucket", "name": "b"}],
        "components": [
            {"id": "infra", "tool": "opentofu", "resources": ["b"]},
            *[{"id": f"c{i}", "tool": t} for i, t in enumerate(tools)],
        ],
    }


FLAT = {"resources": [{"type": "aws_s3_bucket", "name": "b"}]}


# ---------------------------------------------------------------------------
# resolve_cm_tool - spec wins
# ---------------------------------------------------------------------------


def test_infra_plus_ansible_resolves_ansible():
    assert resolve_cm_tool(composite("ansible"), "none") == "ansible"


def test_first_of_many_cm_components_wins():
    assert resolve_cm_tool(composite("chef", "puppet"), "ansible") == "chef"


def test_spec_wins_over_conflicting_election():
    # Election ansible, component chef -> chef executes (workflow.py promise).
    assert resolve_cm_tool(composite("chef"), "ansible") == "chef"


def test_election_none_with_cm_component_still_derives_tool():
    assert resolve_cm_tool(composite("puppet"), "none") == "puppet"


def test_json_string_spec_is_parsed():
    assert resolve_cm_tool(json.dumps(composite("ansible")), "none") == "ansible"


# ---------------------------------------------------------------------------
# resolve_cm_tool - election fallback (flat / no-CM specs)
# ---------------------------------------------------------------------------


def test_flat_legacy_spec_falls_back_to_election():
    assert resolve_cm_tool(FLAT, "ansible") == "ansible"


def test_election_case_insensitive():
    assert resolve_cm_tool(FLAT, "  Chef ") == "chef"


def test_invalid_election_collapses_to_none():
    assert resolve_cm_tool(FLAT, "cfengine") == "none"


def test_no_spec_no_election_is_none():
    assert resolve_cm_tool(None, None) == "none"


def test_junk_inputs_never_raise():
    for junk in (None, "", "not json", 42, [], object(), {"no": "markers"}):
        assert resolve_cm_tool(junk, "ansible") in ("ansible", "none")
        assert isinstance(resolve_cm_tool(junk, "ansible"), str)


# ---------------------------------------------------------------------------
# is_composite_spec
# ---------------------------------------------------------------------------


def test_composite_true_when_both_classes_present():
    assert is_composite_spec(composite("ansible")) is True
    assert is_composite_spec(json.dumps(composite("chef"))) is True


def test_flat_legacy_is_not_composite():
    assert is_composite_spec(FLAT) is False


def test_cm_only_is_not_composite():
    spec = {"components": [{"id": "c", "tool": "ansible"}]}
    assert is_composite_spec(spec) is False


def test_junk_is_not_composite():
    for junk in (None, "", "plain string", 7, [], {}):
        assert is_composite_spec(junk) is False
