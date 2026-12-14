# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the zero-overlap hard rule v2.

Two guarantees pinned here:

1. KIND-AWARE endpoint exemption -- an edge polyline may touch its
   endpoints' own ICON squares but must never run over ANY label text
   (router rejection + audit report, services.diagram_routing /
   services.diagram_render.audit_edge_overlaps).
2. Container-border label clearance -- wide bottom labels of icons near
   or outside a container edge must not pierce the container OUTLINE;
   the normalize pass nudges them clear and the audit reports residual
   violations with kind "cborder".
"""

import os
import xml.etree.ElementTree as ET

import pytest

from services.diagram_render import (
    _collect_obstacle_boxes,
    audit_edge_overlaps,
    container_border_rects,
    label_crosses_container_border,
    normalize_drawio_document,
)

_ICON_STYLE = (
    "sketch=0;outlineConnect=0;fontColor=#232F3E;strokeColor=#ffffff;"
    "dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;"
    "fontSize=14;aspect=fixed;shape=mxgraph.aws4.resourceIcon;rounded=1;"
    "fillColor=#C925D1;resIcon=mxgraph.aws4.kinesis_data_streams"
)

_PLAIN_STYLE = "rounded=1;html=1;fillColor=#FFFFFF;"

_EDGE_STYLE = "edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;strokeWidth=2;"


def _icon(cid: str, x: int, y: int, value: str) -> str:
    return (
        f'<mxCell id="{cid}" value="{value}" style="{_ICON_STYLE}"'
        f' x="{x}" y="{y}" w="78" h="78" vertex="1" parent="1"/>'
    )


def _container(cid: str, x: int, y: int, w: int, h: int) -> str:
    style = (
        "shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_vpc2;"
        "strokeColor=#232F3E;fillColor=none;container=1;verticalAlign=top;"
        "align=left;"
    )
    return (
        f'<mxCell id="{cid}" value="VPC" style="{style}"'
        f' x="{x}" y="{y}" w="{w}" h="{h}" vertex="1" parent="1"/>'
    )


def _edge(eid: str, sid: str, tid: str, value: str = "") -> str:
    return (
        f'<mxCell id="{eid}" edge="1" source="{sid}" target="{tid}"'
        f' value="{value}" style="{_EDGE_STYLE}"/>'
    )


def _full_doc(cells: str) -> str:
    return (
        '<mxfile host="t" type="device"><diagram id="d" name="Page-1">'
        '<mxGraphModel dx="800" dy="600" grid="1" gridSize="10" guides="1" '
        'tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1" '
        'pageWidth="1600" pageHeight="1200" math="0" shadow="0"><root>'
        '<mxCell id="0"/><mxCell id="1" parent="0"/>'
        f"{cells}"
        "</root></mxGraphModel></diagram></mxfile>"
    )


def _cell(doc: str, cid: str) -> ET.Element:
    for cell in ET.fromstring(doc).iter("mxCell"):
        if cell.get("id") == cid:
            return cell
    raise AssertionError(f"cell {cid} not found")


def _geo(doc: str, cid: str) -> tuple[float, float]:
    child = _cell(doc, cid).find('mxGeometry[@as="geometry"]')
    assert child is not None, f"cell {cid} has no geometry child"
    return float(child.get("x", 0)), float(child.get("y", 0))


def _waypoints(doc: str, eid: str) -> list[tuple[float, float]]:
    geo = _cell(doc, eid).find('mxGeometry[@as="geometry"]')
    if geo is None:
        return []
    arr = geo.find('Array[@as="points"]')
    if arr is None:
        return []
    return [
        (float(p.get("x", 0)), float(p.get("y", 0)))
        for p in arr.findall("mxPoint")
    ]


def _anchor_style(doc: str, eid: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for token in _cell(doc, eid).get("style", "").split(";"):
        if "=" in token:
            key, _, value = token.partition("=")
            out[key.strip()] = value.strip()
    return out


def _label_box_of(doc: str, cid: str):
    for box in _collect_obstacle_boxes(ET.fromstring(doc)):
        if box.owner_id == cid and box.kind == "label":
            return (box.x, box.y, box.w, box.h)
    raise AssertionError(f"no label box for {cid}")


class TestEndpointLabelExemption:
    def test_same_column_route_avoids_endpoint_label(self):
        # src BELOW tgt, one column, both bottom-labelled with long-ish
        # values: the bare vertical D route would run straight through the
        # target's hanging label. After normalize the audit is empty AND
        # the route detours (waypoints and/or side anchors); the endpoint
        # label VALUES stay intact.
        fragment = _full_doc(
            _icon("tgt", 300, 100, "Kinesis Data Streams")
            + _icon("src", 300, 360, "Kinesis Firehose Delivery Stream")
            + _edge("e", "src", "tgt", "delivery stream")
        )
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        wps = _waypoints(doc, "e")
        style = _anchor_style(doc, "e")
        bare_vertical = (
            not wps
            and style.get("exitY") in {"0", "1"}
            and style.get("entryY") in {"0", "1"}
        )
        assert not bare_vertical, "route must not be a bare vertical line"
        # Endpoint labels INTACT (values kept verbatim).
        assert _cell(doc, "tgt").get("value") == "Kinesis Data Streams"
        assert _cell(doc, "src").get("value") == "Kinesis Firehose Delivery Stream"

    def test_audit_detects_endpoint_label_crossing(self):
        # Hand-built doc (NO normalize): a vertical edge runs straight
        # through the TARGET's own label box. The narrowed exemption must
        # let the audit see it (>= 1 violation naming the label owner).
        edge = (
            '<mxCell id="e" edge="1" source="s" target="t"'
            ' style="html=1;exitX=0.5;exitY=0;entryX=0.5;entryY=1;">'
            '<mxGeometry relative="1" as="geometry"/></mxCell>'
        )
        doc = _full_doc(
            _icon("t", 300, 100, "Lambda resolver")
            + _icon("s", 300, 400, "IAM role")
            + edge
        )
        violations = audit_edge_overlaps(doc)
        assert len(violations) >= 1
        kinds = {pair for record in violations for pair in record.overlaps}
        assert ("t", "label") in kinds


class TestContainerBorderClearance:
    def test_container_border_nudge(self):
        # Icon just OUTSIDE a container's right edge, its 160px label
        # straddling the border by ~1px => after normalize the label
        # clears the border, the cborder audit is empty, and the icon
        # moved MINIMALLY (small straddle => displacement <= 40px).
        fragment = _full_doc(
            _container("vpc", 100, 100, 200, 200)
            + _icon("cache", 340, 150, "ElastiCache Redis")
        )
        before_x = 340.0  # emitted position (attribute-form geometry)
        doc = normalize_drawio_document(fragment)
        after_x = _geo(doc, "cache")[0]
        label = _label_box_of(doc, "cache")
        borders = container_border_rects(ET.fromstring(doc))
        assert borders, "container must be detected"
        assert not any(
            label_crosses_container_border(label, rect[1:]) for rect in borders
        )
        assert audit_edge_overlaps(doc) == []
        displacement = abs(after_x - before_x)
        assert 0 < displacement <= 40, f"nudge not minimal: {displacement}px"

    def test_container_inside_unaffected(self):
        # Icon fully INSIDE the container with its label inside too:
        # borders are NOT obstacles for interior icons => no movement.
        fragment = _full_doc(
            _container("vpc", 100, 100, 400, 400)
            + _icon("inner", 200, 200, "Inside Service")
        )
        doc = normalize_drawio_document(fragment)
        assert _geo(doc, "inner") == (200.0, 200.0), (
            "interior icon must not move"
        )
        assert audit_edge_overlaps(doc) == []


class TestIdempotencyAndReplay:
    _FIXTURE = (
        _full_doc(
            # Fix 1 shape: same-column labelled pair with a blocked direct.
            _icon("tgt", 300, 100, "Kinesis Data Streams")
            + _icon("src", 300, 360, "Kinesis Firehose Delivery Stream")
            + _edge("e", "src", "tgt", "delivery stream")
            # Fix 2 shape: border-straddling label outside the container.
            + _container("vpc", 100, 100, 200, 200)
            + _icon("cache", 340, 150, "ElastiCache Redis")
            + _edge("e2", "src", "cache", "cache lookup")
        )
    )

    def test_idempotent_with_new_passes(self):
        once = normalize_drawio_document(self._FIXTURE)
        twice = normalize_drawio_document(once)
        assert twice == once
        assert audit_edge_overlaps(once) == []

    @pytest.mark.skipif(
        not os.path.exists(
            os.path.expanduser("~/.hermes/cache/scratch/urlshort_diagram.drawio")
        ),
        reason="live artifact not present on this machine",
    )
    def test_real_artifact_replay(self):
        # REAL ARTIFACT REPLAY: the live urlshort diagram normalizes to a
        # document that audits clean under the NEW audit (endpoint labels
        # included). The pre-normalize raw file MAY report violations --
        # that is expected; only the normalized output must be clean.
        path = os.path.expanduser("~/.hermes/cache/scratch/urlshort_diagram.drawio")
        with open(path) as fh:
            raw = fh.read()
        doc = normalize_drawio_document(raw)
        assert audit_edge_overlaps(doc) == []
        # Determinism on the real artifact too.
        assert normalize_drawio_document(doc) == doc
