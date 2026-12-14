# SPDX-License-Identifier: MPL-2.0
"""Unit tests for collision-aware EDGE-LABEL placement + audit coverage.

Hard rule covered: after normalization NO edge label may overlap any icon
box, icon label box, other edge label, or another edge's polyline --
labels are POSITIONED (draw.io ``<mxPoint as="offset">`` shift from the
default path midpoint) whenever a clean position exists; deletion is the
last-resort fallback. ``audit_edge_overlaps`` models the same label
footprint (:func:`_edge_label_box`), so placement-clean implies
audit-clean.
"""

import xml.etree.ElementTree as ET

from services.diagram_render import (
    audit_edge_overlaps,
    normalize_drawio_document,
)

_ICON_STYLE = (
    "sketch=0;outlineConnect=0;fontColor=#232F3E;strokeColor=#ffffff;"
    "dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;"
    "fontSize=14;aspect=fixed;shape=mxgraph.aws4.resourceIcon;rounded=1;"
    "fillColor=#C925D1;resIcon=mxgraph.aws4.rds_postgresql_instance"
)

_PLAIN_STYLE = "rounded=1;html=1;fillColor=#FFFFFF;"

_EDGE_STYLE = "edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;strokeWidth=2;"


def _geometry_child(cell: ET.Element) -> ET.Element | None:
    return next(
        (
            c
            for c in cell
            if isinstance(c.tag, str)
            and c.tag.split("}")[-1] == "mxGeometry"
            and c.get("as") == "geometry"
        ),
        None,
    )


def _label_offset(doc: str, edge_id: str) -> tuple[float, float] | None:
    """The written ``<mxPoint as="offset">`` label shift, or None."""
    for cell in ET.fromstring(doc).iter("mxCell"):
        if cell.get("id") == edge_id:
            geo = _geometry_child(cell)
            if geo is None:
                return None
            for c in geo:
                if (
                    isinstance(c.tag, str)
                    and c.tag.split("}")[-1] == "mxPoint"
                    and c.get("as") == "offset"
                ):
                    return (float(c.get("x", 0)), float(c.get("y", 0)))
            return None
    raise AssertionError(f"edge {edge_id} not found")


def _cell_value(doc: str, cell_id: str) -> str:
    for cell in ET.fromstring(doc).iter("mxCell"):
        if cell.get("id") == cell_id:
            return cell.get("value", "") or ""
    raise AssertionError(f"cell {cell_id} not found")


def _icon(cid: str, x: int, y: int, value: str = "Node") -> str:
    return (
        f'<mxCell id="{cid}" value="{value}" style="{_ICON_STYLE}"'
        f' x="{x}" y="{y}" w="78" h="78" vertex="1" parent="1"/>'
    )


def _rect(cid: str, x: int, y: int, w: int, h: int) -> str:
    return (
        f'<mxCell id="{cid}" value="" style="{_PLAIN_STYLE}"'
        f' x="{x}" y="{y}" w="{w}" h="{h}" vertex="1" parent="1"/>'
    )


def _edge(eid: str, sid: str, tid: str, value: str = "") -> str:
    value_attr = f' value="{value}"' if value else ""
    return (
        f'<mxCell id="{eid}"{value_attr} edge="1" source="{sid}"'
        f' target="{tid}" style="{_EDGE_STYLE}"/>'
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


class TestEdgeLabelPlacement:
    def test_colliding_edge_label_repositioned(self):
        # Column s->t with a plain rect blocking the direct vertical route:
        # the router takes a corridor Z whose path midpoint lands inside
        # the neighbour icon's bottom-label box. The label must MOVE (not
        # die) and the result must audit clean.
        fragment = (
            _icon("s", 200, 100, "Source")
            + _icon("t", 200, 420, "Target")
            + _rect("blkcol", 200, 280, 78, 78)
            + _icon("busy", 430, 200, "Busy")
            + _edge("e20", "s", "t", "upload image")
        )
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        # Value KEPT (positioned, never deleted when a clean spot exists).
        assert _cell_value(doc, "e20") == "upload image"
        offset = _label_offset(doc, "e20")
        assert offset is not None, "colliding label must carry an offset"
        assert offset != (0.0, 0.0), "label must move off the default midpoint"

    def test_clean_label_keeps_default(self):
        # Two adjacent plain rects, single-segment route: the default
        # midpoint is already clean => value kept, NO offset child written.
        fragment = (
            _rect("s", 150, 100, 78, 78)
            + _rect("t", 450, 100, 78, 78)
            + _edge("e1", "s", "t", "ok")
        )
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        assert _cell_value(doc, "e1") == "ok"
        assert _label_offset(doc, "e1") is None, (
            "clean default label must not be shifted"
        )

    def test_dense_case_suppresses_label(self):
        # Short edge wedged between two bottom-labelled icons: EVERY
        # candidate position (on-path + lateral rings) collides with the
        # source icon's label box => last-resort suppression, never crash.
        fragment = (
            _icon("s", 200, 100, "Source")
            + _icon("t", 200, 240, "Target")
            + _edge("e3", "s", "t", "go")
        )
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        assert _cell_value(doc, "e3") == "", "uncleanable label must be stripped"

    def test_idempotent(self):
        # Placement writes the offset once; a second normalize pass
        # recomputes the same clean position => byte-identical document.
        fragment = (
            _icon("s", 200, 100, "Source")
            + _icon("t", 200, 420, "Target")
            + _rect("blkcol", 200, 280, 78, 78)
            + _icon("busy", 430, 200, "Busy")
            + _edge("e20", "s", "t", "upload image")
        )
        once = normalize_drawio_document(fragment)
        twice = normalize_drawio_document(once)
        assert twice == once


class TestEdgeLabelAudit:
    def test_audit_detects_unplaced_colliding_label(self):
        # Hand-built doc (NO normalization): straight edge whose DEFAULT
        # midpoint label lands on the neighbour icon's bottom-label box.
        # The polyline itself is clean -- only the LABEL branch fires.
        doc = _full_doc(
            _rect("s", 100, 91, 78, 78)
            + _rect("t", 500, 91, 78, 78)
            + _icon("blk", 300, 50, "Blocker")
            + '<mxCell id="e1" value="upload image" edge="1" source="s"'
            ' target="t" style="exitX=1;exitY=0.5;entryX=0;entryY=0.5;'
            'html=1;"/>'
        )
        violations = audit_edge_overlaps(doc)
        assert violations, "unplaced colliding label must be detected"
        entry = next(v for v in violations if v.edge_id == "e1")
        kinds = {kind for _owner, kind in entry.overlaps}
        assert kinds & {"label", "icon", "elabel", "eline"}, kinds

    def test_two_edge_labels_do_not_collide(self):
        # Two edges between the SAME pair share one polyline; both labels
        # must be placed (opposite lateral sides) without overlapping each
        # other or the shared line beyond LINE_CLEARANCE.
        fragment = (
            _rect("s", 150, 100, 78, 78)
            + _rect("t", 550, 100, 78, 78)
            + _edge("ea", "s", "t", "alpha")
            + _edge("eb", "t", "s", "beta")
        )
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        assert _cell_value(doc, "ea") == "alpha"
        assert _cell_value(doc, "eb") == "beta"
        off_a = _label_offset(doc, "ea")
        off_b = _label_offset(doc, "eb")
        assert off_a is not None and off_b is not None, (
            "parallel-edge labels must both be positioned"
        )
        assert off_a[1] * off_b[1] < 0, "labels must sit on opposite sides"
