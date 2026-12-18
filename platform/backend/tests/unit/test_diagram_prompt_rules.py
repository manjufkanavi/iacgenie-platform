# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the connection/label prompt rules and the
``count_diagram_connections`` post-check helper.

Kept out of ``tests/unit/test_diagram_task_wiring.py`` because that module
imports celery_worker -> app_factory -> opentelemetry chain, which fails
collection in environments with an incompatible otel util.types build
(pre-existing, unrelated to diagram logic). Only pure services modules are
imported here so these rules stay verified everywhere.
"""

import pytest

from services import diagram_render, diagram_sidecar

_COMPONENT_STYLE = (
    "sketch=0;fontColor=#232F3E;verticalLabelPosition=bottom;"
    "shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.ec2;"
)
_CONTAINER_STYLE = (
    "shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_region;"
    "container=1;"
)


def _doc(cells: str) -> str:
    return (
        "<mxfile><diagram><mxGraphModel><root>"
        '<mxCell id="0"/>'
        '<mxCell id="1" parent="0"/>'
        f"{cells}"
        "</root></mxGraphModel></diagram></mxfile>"
    )


def _component(i: int) -> str:
    return (
        f'<mxCell id="c{i}" value="C{i}" vertex="1" parent="1" '
        f'style="{_COMPONENT_STYLE}"/>'
    )


def _edge_attr_form(i: int) -> str:
    # edge="1" form (no reliance on source/target).
    return f'<mxCell id="e{i}" edge="1" source="c1" target="c2" parent="1"/>'


def _edge_endpoint_form(i: int) -> str:
    # source+target form without the edge attribute.
    return f'<mxCell id="e{i}" source="c1" target="c2" parent="1"/>'


class TestPromptConnectionRules:
    def test_prompt_requires_connections(self):
        prompt = diagram_sidecar.build_diagram_prompt({"stack": "vpc"})
        assert "orthogonalEdgeStyle" in prompt
        assert "source/target" in prompt
        assert "connection" in prompt.lower()

    def test_prompt_requires_short_labels(self):
        prompt = diagram_sidecar.build_diagram_prompt({"stack": "vpc"})
        lower = prompt.lower()
        assert "parenthetical" in lower
        assert "SHORT" in prompt

    def test_prompt_wrapper_still_bounded_with_huge_spec(self):
        huge = {"blob": "x" * (diagram_sidecar.PROMPT_MAX_CHARS * 2)}
        prompt = diagram_sidecar.build_diagram_prompt(huge)
        assert len(prompt) < diagram_sidecar.PROMPT_MAX_CHARS + 6_000
        assert "[truncated]" in prompt


class TestCountDiagramConnections:
    def test_under_connected_sample_flagged(self):
        # The measured artifact shape: 24 components (+1 container), 6 edges.
        cells = "".join(_component(i) for i in range(24))
        cells += f'<mxCell id="vpc" value="VPC" vertex="1" parent="1" style="{_CONTAINER_STYLE}"/>'
        cells += "".join(_edge_attr_form(i) for i in range(6))
        components, edges = diagram_render.count_diagram_connections(_doc(cells))
        assert (components, edges) == (24, 6)
        # Under-connected heuristic: components>=8 and edges*2 < components.
        assert components >= 8 and edges * 2 < components

    def test_well_connected_sample_sufficient(self):
        cells = "".join(_component(i) for i in range(24))
        cells += "".join(_edge_attr_form(i) for i in range(10))
        cells += "".join(_edge_endpoint_form(i) for i in range(4))
        components, edges = diagram_render.count_diagram_connections(_doc(cells))
        assert (components, edges) == (24, 14)
        assert not (components >= 8 and edges * 2 < components)

    def test_small_diagram_exempt(self):
        # Legitimately sparse small stacks (<8 components) are never flagged.
        cells = _component(1) + _component(2) + _component(3)
        cells += _edge_attr_form(1) + _edge_endpoint_form(2)
        components, edges = diagram_render.count_diagram_connections(_doc(cells))
        assert (components, edges) == (3, 2)
        assert not (components >= 8 and edges * 2 < components)

    def test_containers_excluded_from_component_count(self):
        cells = (
            f'<mxCell id="vpc" value="VPC" vertex="1" parent="1" style="{_CONTAINER_STYLE}"/>'
            f'<mxCell id="sub" value="Subnet" vertex="1" parent="1"'
            ' style="shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_public_subnet;"/>'
            + _component(1)
        )
        components, edges = diagram_render.count_diagram_connections(_doc(cells))
        assert components == 1
        assert edges == 0

    def test_edges_counted_via_both_forms(self):
        cells = _edge_attr_form(1) + _edge_endpoint_form(2)
        components, edges = diagram_render.count_diagram_connections(_doc(cells))
        assert edges == 2
        assert components == 0

    def test_unparseable_input_raises_value_error(self):
        with pytest.raises(ValueError):
            diagram_render.count_diagram_connections("<mxfile><root>")


# ============================================================================
# Card P0.2 — composite-component awareness in build_diagram_prompt
# ============================================================================


from pathlib import Path

from services.diagram_sidecar import PROMPT_MAX_CHARS, build_diagram_prompt

_P02_RESOURCES = [
    {"type": "aws_vpc", "name": "main", "count": 1, "settings": {"cidr": "10.0.0.0/16"}}
]
_P02_LEGACY_SPEC = {
    "provider": "aws",
    "resources": _P02_RESOURCES,
    "tags": {"ManagedBy": "agentic-loop"},
}
_P02_COMPOSITE_SPEC = {
    "provider": "aws",
    "resources": _P02_RESOURCES,
    "tags": {"ManagedBy": "agentic-loop"},
    "architecture_pattern": "vpc-plus-instance",
    "components": [
        {"id": "infra", "tool": "opentofu", "resources": _P02_RESOURCES},
        {
            "id": "webcfg",
            "tool": "ansible",
            "intent": "install & enable nginx serving /var/www/index.html",
            "targets": {"from_component": "infra", "selector": "aws_instance.web"},
        },
    ],
}

_GOLDEN_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "diagram" /
    "legacy_prompt_golden.txt"
)


class TestCompositePromptGuidance:
    def test_composite_gets_cm_layer_block(self):
        prompt = build_diagram_prompt(_P02_COMPOSITE_SPEC)
        assert "CONFIGURATION-MANAGEMENT LAYER" in prompt
        assert "ansible" in prompt
        assert "install & enable nginx serving /var/www/index.html" in prompt
        assert "Component plan" in prompt
        assert "aws_instance.web" in prompt  # target selector visible
        assert "(from infra)" in prompt
        # legacy wrapper tail still present with the full serialized spec
        assert "Infrastructure specification:" in prompt
        assert '"architecture_pattern": "vpc-plus-instance"' in prompt
        # CM block sits BETWEEN rule 8 and the spec tail
        assert prompt.index("LABELS MUST BE SHORT") < prompt.index(
            "CONFIGURATION-MANAGEMENT LAYER"
        ) < prompt.index("Infrastructure specification:")

    def test_legacy_prompt_byte_identical_to_golden(self):
        """Byte-identity pin for the supervisor's hard constraint.

        Golden fixture generated from PRE-P0.2 code via:
            cd platform/backend && .venv/bin/python -c \\
              "from pathlib import Path; from services.diagram_sidecar import \\
              build_diagram_prompt; ..."
        Any intentional wrapper change requires regenerating
        tests/fixtures/diagram/legacy_prompt_golden.txt.
        """
        golden = _GOLDEN_PATH.read_text(encoding="utf-8")
        assert build_diagram_prompt(_P02_LEGACY_SPEC) == golden

    def test_string_spec_has_no_cm_block(self):
        prompt = build_diagram_prompt("VPC + 2 subnets")
        assert "CONFIGURATION-MANAGEMENT LAYER" not in prompt

    def test_opentofu_only_composite_has_no_cm_block(self):
        spec = dict(_P02_LEGACY_SPEC)
        spec["components"] = [{"id": "infra", "tool": "opentofu", "resources": []}]
        prompt = build_diagram_prompt(spec)
        assert "CONFIGURATION-MANAGEMENT LAYER" not in prompt

    def test_junk_dict_no_crash_no_cm_block(self):
        prompt = build_diagram_prompt({"foo": 1})
        assert "CONFIGURATION-MANAGEMENT LAYER" not in prompt
        assert "Infrastructure specification:" in prompt

    def test_oversized_composite_still_bounded(self):
        huge = {
            "resources": [{"type": f"aws_resource_{i}", "name": f"r{i}"} for i in range(500)],
            "components": [
                {"id": "infra", "tool": "opentofu",
                 "resources": [{"type": f"aws_resource_{i}", "name": f"r{i}"} for i in range(500)]},
                {"id": "webcfg", "tool": "ansible", "intent": "z" * 5_000,
                 "targets": {"selector": "aws_instance.web"}},
            ],
        }
        prompt = build_diagram_prompt(huge)
        assert len(prompt) < PROMPT_MAX_CHARS + 6_000
        assert "[truncated]" in prompt
        assert "CONFIGURATION-MANAGEMENT LAYER" in prompt
