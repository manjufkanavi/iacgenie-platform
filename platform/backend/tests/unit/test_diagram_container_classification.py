# SPDX-License-Identifier: MPL-2.0
"""Unit tests for containment-based container classification.

Pins :func:`_is_container_cell` -- the SINGLE source of truth deciding
which cells are containers (never icon obstacles). Rule (a): style markers
(``container=1`` / ``shape=mxgraph.aws4.group``). Rule (b): structural --
>=1 child vertex AND >=2 icon-sized footprints of geometry. The structural
rule is what stops LLM-emitted subnet boxes (dashed ``fillColor=none``
frames WITHOUT any container marker) from being counted as giant "icon"
obstacles: edges legitimately routing INSIDE a subnet no longer trip
phantom audit violations and the router stops avoiding phantom walls.
"""

import os
import xml.etree.ElementTree as ET

import pytest

from services.diagram_render import (
    _child_vertex_ids,
    _collect_obstacle_boxes,
    _is_container_cell,
    audit_edge_overlaps,
)

_ML_PLATFORM_ARTIFACT = os.path.expanduser(
    "~/.hermes/cache/scratch/ml_platform.drawio"
)

# Dashed subnet frame EXACTLY as the LLM emits prvsubnet/pubsubnet: no
# container=*** no group shape -- only paint tokens.
_SUBNET_STYLE = (
    "fillColor=none;strokeColor=#00A4A6;dashed=1;verticalAlign=top;"
    "align=left;fontColor=#147EBA;fontSize=10;rounded=1"
)

_ICON_STYLE = (
    "sketch=0;outlineConnect=0;fontColor=#232F3E;strokeColor=#ffffff;"
    "dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;"
    "fontSize=14;aspect=fixed;shape=mxgraph.aws4.resourceIcon;rounded=1;"
    "resIcon=mxgraph.aws4.kinesis_data_streams"
)

_BARE_ICON_STYLE = (
    "shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.api_gateway;"
    "fillColor=#ED7100;verticalAlign=middle"
)

_REGION_STYLE = (
    "shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_region;"
    "strokeColor=#00A4A6;fillColor=none;container=0;verticalAlign=top;"
    "align=left;"
)


def _root(cells_xml: str) -> ET.Element:
    return ET.fromstring(f"<root>{cells_xml}</root>")


def test_subnet_box_not_an_icon_obstacle():
    """Dashed subnet frames (no style markers) with children are NOT obstacles.

    Two icons sit inside a 300x200 dashed subnet box that carries NO
    ``container=1`` / group marker: :func:`_collect_obstacle_boxes` must
    emit boxes ONLY for the two icons, and an edge routing INSIDE the
    subnet must produce zero audit violations (no phantom "crossing an
    icon" record for the subnet id).
    """
    doc = (
        f'<mxCell id="subnet" value="Private Subnet" style="{_SUBNET_STYLE}"'
        ' x="100" y="100" w="300" h="200" vertex="1" parent="1"/>'
        f'<mxCell id="iconA" value="a" style="{_BARE_ICON_STYLE}"'
        ' x="140" y="150" w="78" h="78" vertex="1" parent="1"/>'
        f'<mxCell id="iconB" value="b" style="{_BARE_ICON_STYLE}"'
        ' x="280" y="150" w="78" h="78" vertex="1" parent="1"/>'
        '<mxCell id="e1" value="" style="edgeStyle=orthogonalEdgeStyle;"'
        ' edge="1" parent="1" source="iconA" target="iconB">'
        '<mxGeometry relative="1" as="geometry"/></mxCell>'
    )
    root = _root(doc)
    children = _child_vertex_ids(root)
    assert set(children.get("subnet", [])) == {"iconA", "iconB"}
    owners = {box.owner_id for box in _collect_obstacle_boxes(root)}
    assert owners == {"iconA", "iconB"}
    assert audit_edge_overlaps(_root(doc)) == []


def test_structural_container_detection():
    """Rule (b): no style marker + child vertices + large span => container."""
    root = _root(
        f'<mxCell id="grp" value="" style="rounded=1;fillColor=none;"'
        ' x="0" y="0" w="300" h="220" vertex="1" parent="1"/>'
        f'<mxCell id="kid" value="k" style="{_BARE_ICON_STYLE}"'
        ' x="40" y="40" w="78" h="78" vertex="1" parent="grp"/>'
    )
    children = _child_vertex_ids(root)
    elem = next(root.iter("mxCell"))
    assert _is_container_cell(elem, children)


def test_real_icon_never_container():
    """A genuine 78x78 bottom-label resourceIcon (no children) is an obstacle."""
    root = _root(
        f'<mxCell id="ic" value="ECR" style="{_ICON_STYLE}"'
        ' x="10" y="10" w="78" h="78" vertex="1" parent="1"/>'
    )
    children = _child_vertex_ids(root)
    elem = next(root.iter("mxCell"))
    assert not _is_container_cell(elem, children)
    boxes = _collect_obstacle_boxes(root)
    kinds = {(box.owner_id, box.kind) for box in boxes}
    assert ("ic", "icon") in kinds


def test_region_vpc_group_shape_still_container():
    """Rule (a): region/vpc group shapes stay containers even with container=0."""
    root = _root(
        f'<mxCell id="region" value="Region" style="{_REGION_STYLE}"'
        ' x="0" y="0" w="750" h="484" vertex="1" parent="1"/>'
    )
    children = _child_vertex_ids(root)
    elem = next(root.iter("mxCell"))
    assert _is_container_cell(elem, children)
    assert all(box.owner_id != "region" for box in _collect_obstacle_boxes(root))


@pytest.mark.skipif(
    not os.path.exists(_ML_PLATFORM_ARTIFACT),
    reason="live ml_platform.drawio artifact not present",
)
def test_ml_platform_artifact_replay_clean():
    """REAL ARTIFACT REPLAY: all 15 pre-fix violations were subnet-interior
    false positives; after normalization the audit must be clean, and
    normalization must be deterministic (byte-identical on re-run)."""
    from services.diagram_render import normalize_drawio_document

    doc = open(_ML_PLATFORM_ARTIFACT).read()
    once = normalize_drawio_document(doc)
    twice = normalize_drawio_document(once)
    assert once == twice
    assert audit_edge_overlaps(once) == []
