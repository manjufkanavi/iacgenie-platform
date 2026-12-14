# SPDX-License-Identifier: MPL-2.0
"""Unit tests for obstacle-aware edge routing + the overlap audit.

Hard rule covered: every edge polyline must anchor ON its source/target
icon boundary and intersect ZERO other icon boxes and ZERO label boxes
along its route. ``normalize_drawio_document`` rewrites every routable
edge to a canonical obstacle-clean route (services/diagram_routing
planner), and ``audit_edge_overlaps`` is the public proof of cleanliness.
Fixtures reproduce the measured violation SHAPES compactly (blocked
same-column edges, exterior-channel fallbacks, tolerance grazing).
"""

import itertools
import xml.etree.ElementTree as ET

from services import diagram_routing
from services.diagram_render import (
    _collect_obstacle_boxes,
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


def _geo_y(doc: str, cell_id: str) -> float:
    root = ET.fromstring(doc)
    for cell in root.iter("mxCell"):
        if cell.get("id") == cell_id:
            for child in cell:
                if (
                    isinstance(child.tag, str)
                    and child.tag.split("}")[-1] == "mxGeometry"
                    and child.get("as") == "geometry"
                ):
                    return float(child.get("y", 0))
    raise AssertionError(f"cell {cell_id} not found")


def _geo_x(doc: str, cell_id: str) -> float:
    root = ET.fromstring(doc)
    for cell in root.iter("mxCell"):
        if cell.get("id") == cell_id:
            for child in cell:
                if (
                    isinstance(child.tag, str)
                    and child.tag.split("}")[-1] == "mxGeometry"
                    and child.get("as") == "geometry"
                ):
                    return float(child.get("x", 0))
    raise AssertionError(f"cell {cell_id} not found")


def _edge_style(doc: str, edge_id: str) -> dict[str, str]:
    for cell in ET.fromstring(doc).iter("mxCell"):
        if cell.get("id") == edge_id:
            out: dict[str, str] = {}
            for token in cell.get("style", "").split(";"):
                if "=" in token:
                    key, _, value = token.partition("=")
                    out[key.strip()] = value.strip()
            return out
    raise AssertionError(f"edge {edge_id} not found")


def _waypoints(doc: str, edge_id: str) -> list[tuple[float, float]]:
    for cell in ET.fromstring(doc).iter("mxCell"):
        if cell.get("id") == edge_id:
            geo = cell.find('mxGeometry[@as="geometry"]')
            if geo is None:
                return []
            arr = geo.find('Array[@as="points"]')
            if arr is None:
                return []
            return [
                (float(p.get("x", 0)), float(p.get("y", 0)))
                for p in arr.findall("mxPoint")
            ]
    raise AssertionError(f"edge {edge_id} not found")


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


def _edge(eid: str, sid: str, tid: str, style: str = _EDGE_STYLE) -> str:
    return f'<mxCell id="{eid}" edge="1" source="{sid}" target="{tid}" style="{style}"/>'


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


def _assert_axis_aligned(points: list[tuple[float, float]]) -> None:
    """Every consecutive pair must share x or y (draw.io renders straight)."""
    for (x1, y1), (x2, y2) in itertools.pairwise(points):
        assert abs(x1 - x2) < 1e-6 or abs(y1 - y2) < 1e-6, f"diagonal leg: {points}"


class TestRouterRewrites:
    def test_crossing_edge_routed_clean(self):
        # Two-column grid: a same-column src->tgt chain blocked by an
        # intervening icon (the live edge-48 shape) plus one badly
        # anchored cross-column edge. Both must come out clean.
        fragment = (
            _icon("s", 150, 100, "Src")
            + _icon("blk", 150, 300, "Blocker")
            + _icon("t", 150, 500, "Tgt")
            + _icon("u", 370, 100, "Peer")
            + _edge("e_st", "s", "t", "html=1;exitX=0.5;exitY=1;entryX=0.5;entryY=0;")
            + _edge("e_su", "s", "u", "html=1;exitX=0.25;exitY=0.9;entryX=0.9;entryY=0.1;")
        )
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        style = _edge_style(doc, "e_st")
        for key in ("exitX", "exitY", "entryX", "entryY"):
            assert style[key] in {"0", "0.5", "1"}, f"{key}={style[key]}"
        assert style["edgeStyle"] == "orthogonalEdgeStyle"
        assert style["rounded"] == "0"
        _assert_axis_aligned(_waypoints(doc, "e_st"))
        _assert_axis_aligned(_waypoints(doc, "e_su"))

    def test_same_row_adjacency_direct(self):
        fragment = _icon("a", 150, 100) + _icon("b", 370, 100) + _edge("e", "a", "b", "html=1;")
        doc = normalize_drawio_document(fragment)
        # Direct horizontal: no waypoints at all.
        assert _waypoints(doc, "e") == []
        style = _edge_style(doc, "e")
        assert style["exitX"] == "1" and style["entryX"] == "0"
        assert style["exitY"] == "0.5" and style["entryY"] == "0.5"
        assert audit_edge_overlaps(doc) == []

    def test_same_column_vertical_direct(self):
        # UPDATED EXPECTATION (kind-aware endpoint exemption): the D
        # same-column direct candidate exits/enters through the endpoints'
        # facing anchors -- but a bottom-labelled endpoint hangs a 160px
        # label DIRECTLY below its icon square, so ANY vertical run between
        # two same-column labelled icons crosses SOME endpoint's label text.
        # Labels are never exempt now (no line may cross ANY label), so the
        # router must detour: side anchors at icon-center height + waypoints.
        fragment = _icon("a", 150, 100) + _icon("b", 150, 300) + _edge("e", "a", "b", "html=1;")
        doc = normalize_drawio_document(fragment)
        wps = _waypoints(doc, "e")
        assert wps, "bare vertical direct route would cross an endpoint label"
        _assert_axis_aligned(wps)
        style = _edge_style(doc, "e")
        # Side anchors (exit/entry on left/right at icon-center height).
        assert style["exitY"] == "0.5" and style["entryY"] == "0.5"
        assert style["exitX"] in {"0", "1"} and style["entryX"] in {"0", "1"}
        assert audit_edge_overlaps(doc) == []

    def test_corridor_route_when_blocked(self):
        # edge-48 reproduction: same-column src/tgt with an icon between;
        # the router must detour through the free band between columns.
        fragment = (
            _icon("s", 150, 100, "Src")
            + _icon("blk", 150, 300, "Blocker")
            + _icon("t", 150, 500, "Tgt")
            + _icon("u", 370, 100, "Peer")
            + _edge("e", "s", "t", "html=1;")
        )
        doc = normalize_drawio_document(fragment)
        wps = _waypoints(doc, "e")
        assert len(wps) == 2, f"expected a 2-waypoint Z-route, got {wps}"
        cx = wps[0][0]
        assert cx == wps[1][0], "corridor leg must be vertical"
        # Free band between the column-1 label box (ends x=269) and the
        # column-2 label box (starts x=309) -- computed, not hardcoded.
        assert 269 < cx < 309, f"corridor x {cx} outside free band"
        for x, y in wps:
            assert x == int(x) and y == int(y), f"waypoint not integer: {(x, y)}"
        _assert_axis_aligned(wps)
        assert audit_edge_overlaps(doc) == []

    def test_exterior_channel_fallback(self):
        # Wide boxes cover the x-axis contiguously -> no free corridor
        # exists; the direct row run crosses both blockers, so the router
        # must fall back to an exterior channel above everything.
        fragment = (
            _rect("s", 0, 300, 78, 78)
            + _rect("m1", 200, 280, 120, 120)
            + _rect("m2", 320, 280, 120, 120)
            + _rect("t", 522, 300, 78, 78)
            + _edge("e", "s", "t", "html=1;")
        )
        doc = normalize_drawio_document(fragment)
        wps = _waypoints(doc, "e")
        assert wps, "channel fallback must add waypoints"
        run_y = max(y for _, y in wps)
        assert run_y < 280, f"horizontal run y={run_y} not above all obstacles"
        _assert_axis_aligned(wps)
        assert audit_edge_overlaps(doc) == []

    def test_normalize_idempotent(self):
        fragment = (
            _icon("s", 150, 100, "Src")
            + _icon("blk", 150, 300, "Blocker")
            + _icon("t", 150, 500, "Tgt")
            + _icon("u", 370, 100, "Peer")
            + _edge("e", "s", "t", "html=1;")
        )
        first = normalize_drawio_document(fragment)
        second = normalize_drawio_document(first)
        # Second pass takes the full-document path; router writes only on
        # difference -> byte-identical no-op.
        assert second == first

    def test_containers_not_obstacles(self):
        # The container/group frame overlapping the route is NOT an
        # obstacle, but the icon nested inside it still is.
        group = (
            '<mxCell id="grp" value="VPC" style="container=1;rounded=0;html=1;"'
            ' x="300" y="500" w="200" h="100" vertex="1" parent="1"/>'
        )
        inner = (
            '<mxCell id="inner" value="" style="' + _PLAIN_STYLE + '"'
            ' x="40" y="20" w="78" h="78" vertex="1" parent="grp"/>'
        )
        fragment = (
            group
            + inner
            + _rect("s", 100, 520, 78, 78)
            + _rect("t", 600, 520, 78, 78)
            + _edge("e", "s", "t", "html=1;")
        )
        doc = normalize_drawio_document(fragment)
        # Route detours around the inner icon; the container is ignored.
        assert audit_edge_overlaps(doc) == []
        owners = {box.owner_id for box in _collect_obstacle_boxes(ET.fromstring(doc))}
        assert "grp" not in owners, "container must not be an obstacle"
        assert "inner" in owners, "nested icon must remain an obstacle"

    def test_audit_detects_endpoint_label_crossing(self):
        # UPDATED SEMANTICS (was test_own_endpoint_exempt): the old audit
        # exempted an edge's own source/target boxes AND labels, so this
        # hand-built doc audited clean while rendering a line straight
        # through both endpoint labels. Under the kind-aware exemption
        # ONLY the endpoints' ICON squares stay exempt -- label text is
        # never exempt -- so the audit MUST report the crossings.
        edge = (
            '<mxCell id="e" edge="1" source="a" target="b"'
            ' style="html=1;exitX=0.5;exitY=1;entryX=0.5;entryY=1;">'
            '<mxGeometry relative="1" as="geometry">'
            '<Array as="points"><mxPoint x="189" y="300"/>'
            '<mxPoint x="539" y="300"/></Array></mxGeometry></mxCell>'
        )
        doc = _full_doc(_icon("a", 150, 100, "A") + _icon("b", 500, 100, "B") + edge)
        violations = audit_edge_overlaps(doc)
        assert len(violations) >= 1
        kinds = {pair for record in violations for pair in record.overlaps}
        assert ("a", "label") in kinds
        assert ("b", "label") in kinds
        # The endpoint ICON squares remain exempt (no "icon" reports here:
        # the polyline only touches the endpoints' own footprints).
        assert not any(kind == "icon" for _owner, kind in kinds)

    def test_full_document_path_routes(self):
        # Exercises the _repair_full_document insertion point: a full
        # mxfile with attribute-form geometry and a blocked same-column
        # edge comes out routed and audit-clean.
        doc_in = _full_doc(
            _icon("s", 150, 100, "Src")
            + _icon("blk", 150, 300, "Blocker")
            + _icon("t", 150, 500, "Tgt")
            + _icon("u", 370, 100, "Peer")
            + _edge("e", "s", "t", "html=1;")
        )
        doc = normalize_drawio_document(doc_in)
        assert audit_edge_overlaps(doc) == []
        assert _waypoints(doc, "e"), "full-doc path must route the blocked edge"


class TestAuditFunction:
    def test_audit_clean_doc_empty(self):
        edge = (
            '<mxCell id="e" edge="1" source="a" target="b"'
            ' style="html=1;exitX=1;exitY=0.5;entryX=0;entryY=0.5;"/>'
        )
        doc = _full_doc(_rect("a", 100, 100, 78, 78) + _rect("b", 300, 100, 78, 78) + edge)
        assert audit_edge_overlaps(doc) == []

    def test_audit_known_crossing_reports(self):
        # Center anchors (defaults) put the arrow straight through the
        # middle icon: exactly one violation naming the crossed box.
        edge = '<mxCell id="e1" edge="1" source="s" target="t" style="html=1;"/>'
        doc = _full_doc(
            _rect("s", 100, 100, 78, 78)
            + _rect("blk", 289, 100, 78, 78)
            + _rect("t", 478, 100, 78, 78)
            + edge
        )
        violations = audit_edge_overlaps(doc)
        assert len(violations) >= 1
        record = violations[0]
        assert record.edge_id == "e1"
        assert record.source_id == "s" and record.target_id == "t"
        assert ("blk", "icon") in record.overlaps

    def test_audit_tolerance_behavior(self):
        # Segment at y=139 grazes a box whose top edge sits at y=139.4
        # (0.4px away): tolerance 0.5 must flag it, 0.1 must not.
        edge = '<mxCell id="e" edge="1" source="s" target="t" style="html=1;"/>'
        doc = _full_doc(
            _rect("s", 100, 100, 78, 78)
            + _rect("graze", 280, 139.4, 78, 78)
            + _rect("t", 400, 100, 78, 78)
            + edge
        )
        assert len(audit_edge_overlaps(doc, tolerance_px=0.5)) >= 1
        assert audit_edge_overlaps(doc, tolerance_px=0.1) == []

    def test_router_margin_exceeds_audit_tol(self):
        # Guards the router-clean implies audit-clean implication.
        assert diagram_routing.ROUTER_MARGIN_PX > 0.5

    def test_unresolvable_edge_untouched(self):
        # Edge pointing at a missing target: skipped by router AND audit,
        # never crashes, style passes through untouched.
        fragment = (
            _icon("a", 100, 100)
            + _edge("e", "a", "ghost", "html=1;exitX=0.25;")
        )
        doc = normalize_drawio_document(fragment)
        style = _edge_style(doc, "e")
        assert style == {"html": "1", "exitX": "0.25"}
        assert _waypoints(doc, "e") == []
        assert audit_edge_overlaps(doc) == []


_PLANNER_KWARGS = {
    "tol": 0.0,
    "margin": diagram_routing.ROUTER_MARGIN_PX,
    "clearance": diagram_routing.CHANNEL_CLEARANCE_PX,
    "max_corridors": diagram_routing.MAX_CORRIDOR_CANDIDATES,
}


class TestPlanRoutePure:
    """Candidate-ordering checks on the planner without any XML."""

    def _plan(self, src, tgt, boxes):
        return diagram_routing.plan_route(src, tgt, "s", "t", boxes, **_PLANNER_KWARGS)

    def test_plan_route_same_row_direct(self):
        route = self._plan(
            diagram_routing.Rect(0, 0, 78, 78),
            diagram_routing.Rect(200, 0, 78, 78),
            [],
        )
        assert route.points == []
        assert route.exit_x == 1.0 and route.entry_x == 0.0
        assert route.exit_y == 0.5 and route.entry_y == 0.5
        assert route.clean

    def test_plan_route_same_column_direct(self):
        route = self._plan(
            diagram_routing.Rect(0, 0, 78, 78),
            diagram_routing.Rect(0, 200, 78, 78),
            [],
        )
        assert route.points == []
        assert route.exit_y == 1.0 and route.entry_y == 0.0
        assert route.clean

    def test_plan_route_corridor_when_blocked(self):
        # Same column with a blocker between; a neighbouring column makes
        # a free vertical corridor at x=239 -- the Z-route must use it.
        route = self._plan(
            diagram_routing.Rect(100, 0, 78, 78),
            diagram_routing.Rect(100, 400, 78, 78),
            [
                diagram_routing.ObstacleBox(100, 200, 78, 78, "blk", "icon"),
                diagram_routing.ObstacleBox(300, 0, 78, 78, "n", "icon"),
            ],
        )
        assert route.clean
        assert len(route.points) == 2
        assert route.points[0][0] == 239 == route.points[1][0]
        # Corridor x=239 sits RIGHT of both rects: exit and re-enter on
        # the facing (right) sides.
        assert route.exit_x == 1.0 and route.entry_x == 1.0

    def test_plan_route_exterior_channel_when_corridors_blocked(self):
        # Contiguous x-coverage -> zero corridors; the clean route must
        # ride the exterior TOP channel above every box.
        route = self._plan(
            diagram_routing.Rect(0, 300, 78, 78),
            diagram_routing.Rect(300, 300, 78, 78),
            [
                diagram_routing.ObstacleBox(100, 280, 80, 120, "m1", "icon"),
                diagram_routing.ObstacleBox(180, 280, 80, 120, "m2", "icon"),
            ],
        )
        assert route.clean
        assert diagram_routing.free_corridor_xs(
            [
                diagram_routing.ObstacleBox(100, 280, 80, 120, "m1", "icon"),
                diagram_routing.ObstacleBox(180, 280, 80, 120, "m2", "icon"),
            ],
            _PLANNER_KWARGS["margin"],
        ) == []
        run_ys = [y for _, y in route.points]
        assert all(y < 280 for y in run_ys), f"not an exterior-top route: {route.points}"
        assert route.exit_y == 0.0 and route.entry_y == 0.0

    def test_plan_route_best_effort_when_all_blocked(self):
        # Every candidate intersects something: the planner must still
        # return a route (never drops the edge) flagged best-effort.
        # The two full-width caps at the endpoint centre-lines seal the
        # last-resort classes too (K has no free band; M's channel legs
        # and kinked variants all cross a cap), keeping the fixture a
        # genuine all-blocked case.
        route = self._plan(
            diagram_routing.Rect(100, 500, 78, 78),
            diagram_routing.Rect(100, 900, 78, 78),
            [
                diagram_routing.ObstacleBox(0, 440, 600, 40, "top", "icon"),
                diagram_routing.ObstacleBox(0, 520, 600, 40, "capS", "icon"),
                diagram_routing.ObstacleBox(0, 700, 600, 40, "mid", "icon"),
                diagram_routing.ObstacleBox(0, 920, 600, 40, "capT", "icon"),
                diagram_routing.ObstacleBox(0, 1000, 600, 40, "bot", "icon"),
            ],
        )
        assert not route.clean
        assert route.hits > 0


# Dense-grid regression geometry (the measured live edge-35 shape): grid
# columns x=40,170,390,610,830; rows y=100,234,368,502; 78x78 icons with
# 160-wide bottom labels (band per row). Every straight corridor-Z clips
# some box and the exterior channels cannot reach the target side column,
# so only the stepped double-corridor candidates come out clean.
_GRID_COLS = (40, 170, 390, 610, 830)
_GRID_ROWS = (100, 234, 368, 502)


def _dense_grid_boxes() -> list[diagram_routing.ObstacleBox]:
    """Icon + label obstacle set mirroring the live artifact's layout."""
    boxes: list[diagram_routing.ObstacleBox] = []
    for r, y in enumerate(_GRID_ROWS):
        for c, x in enumerate(_GRID_COLS):
            owner = f"i{r}{c}"
            boxes.append(diagram_routing.ObstacleBox(x, y, 78, 78, owner, "icon"))
            boxes.append(
                diagram_routing.ObstacleBox(x - 41, y + 82, 160, 56, owner, "label")
            )
    return boxes


def _dense_grid_fragment() -> str:
    """Full 5x4 icon grid plus the edge-35 pair (row1 col1 -> row2 col4)."""
    cells = []
    n = 0
    for _y in _GRID_ROWS:
        for _x in _GRID_COLS:
            cells.append(_icon(f"n{n}", _x, _y, f"Node {n}"))
            n += 1
    # n6 = row 1, col 1 (abs 170,234); n14 = row 2, col 4 (abs 830,368).
    cells.append(_edge("e35", "n6", "n14"))
    return "".join(cells)



# ---------------------------------------------------------------------------
# Near-miss column regression (the measured live chat_diagram shape): the
# LLM emits lanes 80-100px apart (x=260 vs x=340, x=470 vs x=560, ...) which
# the historical round(x/40) bucketing split into different columns, so
# neither the vertical push nor the horizontal widening ever separated them
# and dense edges fell back to best-effort with overlaps.
# ---------------------------------------------------------------------------

_ICON_V = _ICON_STYLE


def _placed_icon(cid: str, x: int, y: int, parent: str = "1", value: str = "Svc") -> str:
    return (
        f'<mxCell id="{cid}" value="{value}" style="{_ICON_V}"'
        f' vertex="1" parent="{parent}">'
        f'<mxGeometry x="{x}" y="{y}" width="78" height="78" as="geometry"/>'
        "</mxCell>"
    )


def _placed_rect(cid: str, x: int, y: int, w: int, h: int, parent: str = "1") -> str:
    return (
        f'<mxCell id="{cid}" value="" style="{_PLAIN_STYLE}"'
        f' vertex="1" parent="{parent}">'
        f'<mxGeometry x="{x}" y="{y}" width="{w}" height="{h}" as="geometry"/>'
        "</mxCell>"
    )


def _container(cid: str, x: int, y: int, w: int, h: int, parent: str = "1") -> str:
    style = (
        "shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_region;"
        "strokeColor=#00A4A6;fillColor=none;container=1;verticalAlign=top;align=left;"
    )
    return (
        f'<mxCell id="{cid}" value="grp" style="{style}"'
        f' vertex="1" parent="{parent}">'
        f'<mxGeometry x="{x}" y="{y}" width="{w}" height="{h}" as="geometry"/>'
        "</mxCell>"
    )


class TestNearMissColumns:
    def test_near_miss_columns_merged(self):
        # Two bottom-labelled icons 80px apart in the SAME row band: the
        # near-miss pair must end up sharing a column or >=220px apart,
        # and the document must audit clean.
        fragment = (
            _placed_icon("a", 260, 100, value="API Gateway")
            + _placed_icon("b", 340, 100, value="Lambda")
            + _edge("e", "a", "b")
        )
        doc = normalize_drawio_document(fragment)
        xa, xb = _geo_x(doc, "a"), _geo_x(doc, "b")
        assert xa == xb or abs(xb - xa) >= 220.0, f"near-miss lane kept: {xa}, {xb}"
        assert audit_edge_overlaps(doc) == []

    def test_near_miss_columns_across_containers(self):
        # The measured live shape: one icon on the page layer at x=260,
        # another nested in a container whose absolute x lands at 340.
        # Per-parent widening used to miss this collision entirely.
        fragment = (
            _container("vpc", 300, 40, 560, 420)
            + _placed_icon("a", 260, 100, value="API Gateway")
            + _placed_icon("b", 40, 200, parent="vpc", value="Lambda")
            + _edge("e", "a", "b")
        )
        doc = normalize_drawio_document(fragment)
        root = ET.fromstring(doc)
        geo = {}
        for cell in root.iter("mxCell"):
            g = cell.find('mxGeometry[@as="geometry"]')
            if g is not None and cell.get("id") in ("a", "b", "vpc"):
                geo[cell.get("id")] = (float(g.get("x", 0)), float(g.get("y", 0)))
        vpc_x, vpc_y = geo["vpc"]
        abs_a = geo["a"][0]
        abs_b = geo["b"][0] + vpc_x
        assert abs_a == abs_b or abs(abs_b - abs_a) >= 220.0, f"{abs_a}, {abs_b}"
        assert audit_edge_overlaps(doc) == []

    def test_chat_artifact_replay(self):
        # Hand-built compact equivalent of ~/.hermes/cache/scratch/
        # chat_diagram.drawio (no external file dependency): staggered
        # rows, near-miss columns (260/340, 470/560, 780/880), a wide
        # non-square vertex treated as an obstacle, and the full edge set
        # including the 6->9 crossing of 8 and the 9->17 crossings of
        # 14/18 that audited at 8 violations pre-fix.
        cells = [
            _container("2", 320, 40, 520, 520),
            _container("3", 10, 45, 500, 270, parent="2"),
            _placed_icon("4", 40, 240, value="Users"),
            _placed_icon("5", 40, 80, value="Cognito"),
            _placed_icon("6", 260, 330, value="API Gateway"),
            _placed_icon("7", 340, 95, parent="3", value="Lambda connect"),
            _placed_icon("8", 340, 235, parent="3", value="Lambda disconnect"),
            _placed_icon("9", 560, 235, parent="3", value="Lambda message"),
            _placed_icon("10", 780, 235, parent="3", value="Lambda presign"),
            _placed_icon("11", 560, 95, parent="3", value="DynamoDB connections"),
            _placed_icon("12", 470, 380, parent="2", value="DynamoDB messages"),
            _placed_icon("13", 780, 95, parent="3", value="IAM Role"),
            _placed_rect("14", 470, 500, 330, 35, parent="2"),
            _placed_icon("15", 880, 110, value="AppSync"),
            _placed_icon("16", 880, 244, value="S3"),
            _placed_icon("17", 880, 390, value="CloudWatch Logs"),
            _placed_icon("18", 880, 530, value="X-Ray"),
        ]
        edge_pairs = [
            ("20", "4", "5"), ("21", "4", "6"), ("22", "4", "15"),
            ("23", "5", "15"), ("24", "6", "7"), ("25", "6", "8"),
            ("26", "6", "9"), ("27", "6", "10"), ("28", "7", "11"),
            ("29", "8", "11"), ("30", "9", "12"), ("31", "9", "15"),
            ("32", "10", "16"), ("33", "13", "7"), ("34", "13", "8"),
            ("35", "13", "9"), ("36", "13", "10"), ("37", "9", "17"),
            ("38", "6", "17"), ("39", "9", "18"),
        ]
        for eid, sid, tid in edge_pairs:
            cells.append(_edge(eid, sid, tid))
        doc = normalize_drawio_document(_full_doc("".join(cells)))
        violations = audit_edge_overlaps(doc)
        assert violations == [], f"replay still violates: {violations}"
        # The historically failing edges exist, are axis-aligned, and are
        # NOT best-effort anymore (no residual overlap flags in the audit).
        _assert_axis_aligned(_waypoints(doc, "26"))
        _assert_axis_aligned(_waypoints(doc, "37"))
        # Determinism: a second normalize is byte-identical.
        assert normalize_drawio_document(doc) == doc


class TestLastResortCandidates:
    """Fix-2 router fallbacks: column detour + canvas-margin channels."""

    def _plan(self, src, tgt, boxes):
        return diagram_routing.plan_route(src, tgt, "s", "t", boxes, **_PLANNER_KWARGS)

    def test_free_gap_spans_helper(self):
        boxes = [
            diagram_routing.ObstacleBox(0, 0, 100, 10, "l", "icon"),
            diagram_routing.ObstacleBox(300, 0, 100, 10, "r", "icon"),
        ]
        spans = diagram_routing._free_gap_spans(boxes, 0.0)
        assert spans == [(100.0, 300.0)]

    def test_canvas_margin_channel_candidate(self):
        # Only the exterior LEFT/RIGHT canvas channels are free: every
        # interior corridor, row band and exterior y-channel clips a wall,
        # so the margin-channel Z must carry the edge cleanly.
        boxes = [
            diagram_routing.ObstacleBox(400, 100, 78, 78, "s", "icon"),
            diagram_routing.ObstacleBox(400, 600, 78, 78, "t", "icon"),
            diagram_routing.ObstacleBox(200, 250, 400, 100, "w1", "icon"),
            diagram_routing.ObstacleBox(200, 450, 400, 100, "w2", "icon"),
        ]
        route = self._plan(
            diagram_routing.Rect(400, 100, 78, 78),
            diagram_routing.Rect(400, 600, 78, 78),
            boxes,
        )
        assert route.clean, f"margin-channel route leaked hits={route.hits}"
        chan_x = min(b.x for b in boxes) - (
            _PLANNER_KWARGS["margin"] + _PLANNER_KWARGS["clearance"]
        )
        assert route.points[0][0] == round(chan_x) == route.points[1][0]
        # Exits/enters through the side FACING the channel.
        assert route.exit_x == 0.0 and route.entry_x == 0.0

    def test_margin_channel_normalize_audit_clean(self):
        # End-to-end through normalize: walls block every interior path,
        # the exterior channel carries the edge, audit stays clean.
        fragment = (
            _rect("s", 400, 100, 78, 78)
            + _rect("t", 400, 600, 78, 78)
            + _rect("w1", 200, 250, 400, 100)
            + _rect("w2", 200, 450, 400, 100)
            + _edge("e", "s", "t")
        )
        doc = normalize_drawio_document(fragment)
        assert audit_edge_overlaps(doc) == []
        pts = _waypoints(doc, "e")
        assert pts and pts[0][0] == pts[1][0], f"no channel vertical: {pts}"

    def test_widest_band_outside_endpoint_spans(self):
        # Column-detour ranking: the widest full-canvas free band OUTSIDE
        # both endpoints' x-spans wins even when narrower bands sit closer
        # to the endpoint midpoint... here the wide left band is the ONLY
        # band outside both spans, so the Z-route must ride it.
        boxes = [
            diagram_routing.ObstacleBox(700, 100, 78, 78, "s", "icon"),
            diagram_routing.ObstacleBox(700, 600, 78, 78, "t", "icon"),
            diagram_routing.ObstacleBox(400, 250, 500, 100, "w1", "icon"),
            diagram_routing.ObstacleBox(400, 450, 500, 100, "w2", "icon"),
            diagram_routing.ObstacleBox(0, 300, 100, 100, "lip", "icon"),
        ]
        route = self._plan(
            diagram_routing.Rect(700, 100, 78, 78),
            diagram_routing.Rect(700, 600, 78, 78),
            boxes,
        )
        assert route.clean, f"detour route leaked hits={route.hits}"
        # Band between the lip's inflated right edge (106) and the walls'
        # inflated left edge (394): midpoint 250 -- outside both endpoint
        # x-spans (700+).
        assert route.points[0][0] == 250 == route.points[1][0]


class TestDenseGridCandidates:
    def _plan(self, src, tgt, boxes):
        return diagram_routing.plan_route(src, tgt, "s", "t", boxes, **_PLANNER_KWARGS)

    def test_edge35_dense_grid_routes_clean(self):
        # The reproducing case: every single-axis candidate (corridor Z,
        # row-channel Z, exterior channels, hybrids) clips some box; the
        # stepped double-corridor route must come out zero-hit.
        src = diagram_routing.Rect(170, 234, 78, 78)
        tgt = diagram_routing.Rect(830, 368, 78, 78)
        route = self._plan(src, tgt, _dense_grid_boxes())
        assert route.clean, f"best-effort route leaked hits={route.hits}"
        assert route.hits == 0
        assert len(route.points) == 4, f"expected stepped route: {route.points}"
        (p0, p1, p2, p3) = route.points
        assert p0[0] == p1[0], "first leg must be a corridor vertical"
        assert p1[1] == p2[1], "middle leg must ride one channel y"
        assert p2[0] == p3[0], "last leg must be a corridor vertical"

    def test_edge35_normalize_audit_clean(self):
        # End-to-end regression through normalize: no best-effort path,
        # audit reports zero violations on the dense grid.
        doc = normalize_drawio_document(_dense_grid_fragment())
        assert audit_edge_overlaps(doc) == []
        style = _edge_style(doc, "e35")
        for key in ("exitX", "exitY", "entryX", "entryY"):
            assert style[key] in {"0", "0.5", "1"}, f"{key}={style[key]}"
        _assert_axis_aligned(_waypoints(doc, "e35"))

    def test_row_channel_selected_when_corridor_blocked(self):
        # Corridors exist but the corridor-Z stubs clip the blocker; the
        # free inter-row band between the source row and target row is
        # the only clean axis -> the row-channel Z must win.
        route = self._plan(
            diagram_routing.Rect(0, 0, 78, 78),
            diagram_routing.Rect(400, 200, 78, 78),
            [
                # Endpoints participate as obstacles (exempt by owner id),
                # exactly like _collect_obstacle_boxes output.
                diagram_routing.ObstacleBox(0, 0, 78, 78, "s", "icon"),
                diagram_routing.ObstacleBox(400, 200, 78, 78, "t", "icon"),
                diagram_routing.ObstacleBox(90, 20, 190, 100, "blk", "icon"),
            ],
        )
        assert route.clean
        assert len(route.points) == 2
        (p0, p1) = route.points
        assert p0[1] == p1[1], "row-channel run must be horizontal"
        # Free band midpoint between the inflated blocker bottom (126)
        # and the inflated target top (194): computed, not hardcoded.
        assert p0[1] == 160
        assert route.exit_y == 1.0 and route.entry_y == 0.0

    def test_stepped_route_determinism(self):
        # Same inputs twice => byte-identical Route (no clock/random).
        boxes = _dense_grid_boxes()
        src = diagram_routing.Rect(170, 234, 78, 78)
        tgt = diagram_routing.Rect(830, 368, 78, 78)
        first = self._plan(src, tgt, boxes)
        second = self._plan(src, tgt, boxes)
        assert first == second

    def test_normalize_dense_grid_idempotent(self):
        fragment = _dense_grid_fragment()
        once = normalize_drawio_document(fragment)
        twice = normalize_drawio_document(once)
        assert twice == once
