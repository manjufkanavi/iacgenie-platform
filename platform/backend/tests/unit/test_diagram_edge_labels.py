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

    def test_dense_case_label_kept_via_detour(self):
        # UPDATED EXPECTATION (kind-aware endpoint exemption): this short
        # same-column edge used to route as a bare vertical THROUGH the
        # source's own hanging label (exempt under the old rule), wedging
        # every label candidate inside that box and forcing suppression.
        # Lines may no longer cross ANY label text, so the router now
        # detours around the endpoint labels (side anchors at icon-center
        # height); a clean label position EXISTS on the new route => the
        # value is kept and the result audits clean.
        fragment = (
            _icon("s", 200, 100, "Source")
            + _icon("t", 200, 240, "Target")
            + _edge("e3", "s", "t", "go")
        )
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        assert _cell_value(doc, "e3") == "go", "clean detour exists: keep label"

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


class TestSuppressionMinimization:
    """Exterior-channel + band-gap candidates minimize label suppression.

    The hard rule (zero overlaps after normalize) is unchanged; these tests
    prove labels are KEPT whenever an open region exists (above the topmost
    obstacle row / below the bottom label row / free bands between adjacent
    icon-label boxes) and that suppression remains the LAST resort only.
    """

    def _sparse_grid_doc(self) -> str:
        # Compact replica of the real artifact's sparse layout: 5 columns
        # at 220px pitch, rows at y=[60,220,400], bottom-labelled icons,
        # 12 labeled edges mimicking the final_diagram.drawio topology.
        cells = (
            _icon("n2", 40, 220, "User")
            + _icon("n3", 260, 220, "S3&lt;br&gt;(image-upload)")
            + _icon("n4", 480, 220, "Lambda&lt;br&gt;(image-resize)")
            + _icon("n5", 260, 400, "S3&lt;br&gt;(processed)")
            + _icon("n6", 700, 60, "Step Functions&lt;br&gt;(pipeline)")
            + _icon("n7", 700, 220, "DynamoDB&lt;br&gt;(image_jobs)")
            + _icon("n8", 700, 400, "SNS&lt;br&gt;(completion)")
            + _icon("n9", 920, 400, "CloudWatch Logs")
            + _icon("n10", 260, 60, "IAM Role&lt;br&gt;(Lambda exec)")
            + _icon("n11", 920, 220, "IAM Role&lt;br&gt;(Step Functions)")
            + _edge("m20", "n2", "n3", "upload image")
            + _edge("m21", "n3", "n4", "ObjectCreated")
            + _edge("m22", "n4", "n5", "save processed")
            + _edge("m23", "n6", "n4", "invoke tasks")
            + _edge("m24", "n6", "n7", "update status")
            + _edge("m25", "n4", "n7", "track job")
            + _edge("m26", "n4", "n8", "notify done")
            + _edge("m27", "n6", "n8", "failure alert")
            + _edge("m28", "n4", "n9", "logs")
            + _edge("m29", "n6", "n9", "logs (ALL)")
            + _edge("m30", "n10", "n4", "execution role")
            + _edge("m31", "n11", "n6", "execution role")
        )
        return _full_doc(cells)

    def test_sparse_grid_keeps_all_labels(self):
        from services.diagram_render import normalize_drawio_document

        doc = normalize_drawio_document(self._sparse_grid_doc())
        assert audit_edge_overlaps(doc) == []
        labeled = [
            c
            for c in ET.fromstring(doc).iter("mxCell")
            if c.get("edge") == "1" and c.get("source")
        ]
        assert len(labeled) == 12
        kept = sum(
            1 for c in labeled if (c.get("value") or "").strip()
        )
        # Baseline (on-path + lateral rings only) suppressed 4 of 12 here;
        # the exterior-channel candidates must recover the open regions.
        assert kept >= 10, f"only {kept}/12 labels kept -- suppression regressed"
        # "ObjectCreated" (real-artifact edge 21 shape) is one of the edges
        # the OLD candidate set suppressed; it must now be KEPT.
        assert _cell_value(doc, "m21") == "ObjectCreated"
        # Determinism / idempotence: second pass byte-identical.
        assert normalize_drawio_document(doc) == doc

    def _exterior_case_doc(self) -> str:
        # Horizontal labeled edge s->t whose default midpoint AND every
        # lateral ring position sit on the shared vertical corridor x=409
        # (edges top->t and t->d both run through it) -- only the exterior
        # channel ABOVE the topmost obstacle row stays clean.
        return (
            _icon("top", 260, 60, "IAM Role&lt;br&gt;(exec)")
            + _icon("s", 260, 220, "S3&lt;br&gt;(upload)")
            + _icon("t", 480, 220, "Lambda&lt;br&gt;(resize)")
            + _icon("d", 260, 400, "S3&lt;br&gt;(processed)")
            + _edge("e_top", "top", "t", "execution role")
            + _edge("e_st", "s", "t", "ObjectCreated")
            + _edge("e_td", "t", "d")
        )

    def test_exterior_channel_candidate_used(self):
        from services import diagram_render as dr

        fragment = self._exterior_case_doc()
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        assert _cell_value(doc, "e_st") == "ObjectCreated", (
            "exterior channel must rescue the colliding label"
        )
        offset = _label_offset(doc, "e_st")
        assert offset is not None
        # The winning spot is the exterior channel far ABOVE the top icon
        # row (y=60): a large negative dy shift, unreachable by rings 1-3.
        assert offset[1] < -100, f"label not placed via exterior channel: {offset}"

        # Proof the OLD candidate set (segment midpoints + lateral rings
        # 1-3) had NO clean position for e_st: replay it against the same
        # obstacle boxes and other-edge polylines. Monotonicity holds --
        # ignoring already-placed labels can only make positions CLEANER,
        # so failing here implies failing during the real placement run.
        root = ET.fromstring(doc)
        boxes = dr._collect_obstacle_boxes(root)
        cells = [dr._Cell(e) for e in root.iter("mxCell")]
        by_id = {c.id: c for c in cells if c.id}
        origins = {c.id: c.abs_origin(by_id) for c in cells}
        routes = {}
        for e in root.iter("mxCell"):
            if e.get("edge") == "1":
                routes[e.get("id", "")] = dr._edge_route_points(e, by_id, origins)
        elem = next(c for c in root.iter("mxCell") if c.get("id") == "e_st")
        pts = routes["e_st"]
        cx, cy, w, h = dr._edge_label_box(elem, pts)
        old_centers = []
        segments = list(zip(pts, pts[1:]))
        old_centers += [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2) for a, b in segments]
        base_shift = h / 2.0 + dr.ELABEL_PAD_Y + dr.LINE_CLEARANCE_PX + 2.0
        for (x1, y1), (x2, y2) in segments:
            mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            signs = ((0.0, -1.0), (0.0, 1.0)) if abs(y1 - y2) < 1e-6 else (
                (-1.0, 0.0), (1.0, 0.0)
            )
            for ring in (1, 2, 3):
                shift = base_shift * ring
                old_centers += [
                    (mx + nx * shift, my + ny * shift) for nx, ny in signs
                ]
        others = [(eid, p) for eid, p in routes.items()]
        for ox, oy in old_centers:
            dx, dy = round(ox - cx), round(oy - cy)
            assert not dr._label_position_clear(
                cx + dx, cy + dy, w, h, boxes, [], others, "e_st"
            ), "old candidate set unexpectedly found a clean spot"

    def test_packed_comb_labels_kept_via_detours(self):
        # UPDATED EXPECTATION (kind-aware endpoint exemption): the packed
        # comb of stacked labelled pairs used to force suppression because
        # each bare-vertical route ran through its source's own exempt
        # label, wedging every candidate position. With labels no longer
        # exempt the router detours around the endpoint labels; each edge
        # label finds a clean position on the detoured route => values
        # kept, audit clean.
        cells = ""
        for i, x in enumerate((200, 420, 640)):
            cells += _icon(f"s{i}", x, 100, f"Src{i}&lt;br&gt;line2")
            cells += _icon(f"t{i}", x, 240, f"Tgt{i}&lt;br&gt;line2")
            cells += _edge(f"e{i}", f"s{i}", f"t{i}", ("alpha", "beta", "gamma")[i])
        doc = normalize_drawio_document(_full_doc(cells))
        assert audit_edge_overlaps(doc) == []
        for i in range(3):
            assert _cell_value(doc, f"e{i}") == ("alpha", "beta", "gamma")[i], (
                "detoured route leaves a clean label position: keep value"
            )
