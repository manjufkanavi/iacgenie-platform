# SPDX-License-Identifier: MPL-2.0
"""Pure-geometry obstacle-aware edge-route planner for drawio diagrams.

Hard rule enforced downstream: every edge polyline must anchor ON the
source/target icon boundary and intersect ZERO other icon boxes and ZERO
label boxes along its route. This module is the deterministic planner:
plain data in, canonical route out. It deliberately imports NOTHING from
``services.diagram_render`` (no ElementTree, no XML) so there is no
circular dependency and the planner is trivially unit-testable; the
renderer collects obstacle boxes and writes the chosen route back.

Determinism contract: no randomness, no clock reads, stable sort orders.
The same inputs always produce byte-identical ``Route`` outputs, which is
what makes the router pass idempotent inside normalize.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import NamedTuple

# Obstacle inflation applied before intersection tests. Must EXCEED the
# audit tolerance (0.5px in services.diagram_render.audit_edge_overlaps)
# and the reference auditor's TOL (1.0px) so that a router-clean route
# implies an audit-clean route.
ROUTER_MARGIN_PX = 6.0

# Exterior channel offset: horizontal runs above/below ALL obstacle boxes
# sit this many px clear of the bounding extents.
CHANNEL_CLEARANCE_PX = 12.0

# Per-edge bound on corridor candidates tried (performance on dense docs).
MAX_CORRIDOR_CANDIDATES = 6

# Alignment tolerances for the direct same-row (E) / same-column (D) cases.
ROW_EPS = 1.0
COL_EPS = 1.0


class ObstacleBox(NamedTuple):
    """One forbidden rectangle in ABSOLUTE document coordinates."""

    x: float
    y: float
    w: float
    h: float
    owner_id: str
    kind: str  # "icon" or "label"


class Rect(NamedTuple):
    """Absolute bounding box of an edge endpoint (source or target)."""

    x: float
    y: float
    w: float
    h: float


class Route(NamedTuple):
    """A canonical, fully axis-aligned route between two rects.

    ``exit_*``/``entry_*`` are boundary anchor FRACTIONS of the source /
    target bbox (draw.io ``exitX/exitY/entryX/entryY`` semantics).
    ``points`` are ABSOLUTE integer waypoints between the anchors (empty
    for direct E/D routes). ``clean``/``hits`` describe the FINAL rounded
    polyline: a clean route intersects zero non-exempt obstacles.
    """

    exit_x: float
    exit_y: float
    entry_x: float
    entry_y: float
    points: list[tuple[float, float]]
    clean: bool
    hits: int


def segment_hits_box(
    p1: tuple[float, float],
    p2: tuple[float, float],
    box: ObstacleBox,
    tol: float,
) -> bool:
    """True when an AXIS-ALIGNED segment intersects the tol-inflated box.

    Diagonal segments never occur in normalized output (the planner emits
    consecutive points sharing x or y) and are reported as no-hit.
    """
    x1, y1 = p1
    x2, y2 = p2
    rx1 = box.x - tol
    ry1 = box.y - tol
    rx2 = box.x + box.w + tol
    ry2 = box.y + box.h + tol
    if abs(x1 - x2) < 1e-6:  # vertical
        if not (rx1 <= x1 <= rx2):
            return False
        lo, hi = min(y1, y2), max(y1, y2)
        return lo < ry2 and hi > ry1
    if abs(y1 - y2) < 1e-6:  # horizontal
        if not (ry1 <= y1 <= ry2):
            return False
        lo, hi = min(x1, x2), max(x1, x2)
        return lo < rx2 and hi > rx1
    return False


def polyline_hit_count(
    points: Sequence[tuple[float, float]],
    boxes: Iterable[ObstacleBox],
    exempt_owner_ids: Iterable[str],
    tol: float,
) -> int:
    """Count DISTINCT obstacle boxes hit by a polyline (each counted once).

    Boxes owned by ``exempt_owner_ids`` (the edge's own source/target icon
    and label boxes) are exempt -- an arrow may legitimately leave and
    enter through its endpoints' own footprint.
    """
    exempt = set(exempt_owner_ids)
    count = 0
    for box in boxes:
        if box.owner_id in exempt:
            continue
        for i in range(len(points) - 1):
            if segment_hits_box(points[i], points[i + 1], box, tol):
                count += 1
                break
    return count


def free_corridor_xs(boxes: Iterable[ObstacleBox], margin: float) -> list[float]:
    """Midpoints of x-gaps free of margin-inflated obstacle boxes.

    Merges the inflated x-intervals of every box and reports the midpoint
    of each gap between consecutive merged intervals, sorted ascending.
    A vertical run at such an x intersects no box horizontally, which is
    what makes corridor descents/ascents provably clean on that leg.
    """
    intervals = sorted((b.x - margin, b.x + b.w + margin) for b in boxes)
    return _free_gap_mids(intervals)


def free_channel_ys(
    boxes: Iterable[ObstacleBox],
    margin: float,
    x_lo: float | None = None,
    x_hi: float | None = None,
) -> list[float]:
    """Midpoints of y-gaps free of margin-inflated obstacle boxes.

    Mirror image of :func:`free_corridor_xs` on the other axis: when
    ``x_lo``/``x_hi`` bound a horizontal run, only boxes overlapping that
    x-span constrain the channel -- the dense-grid refinement that keeps
    inter-row bands usable even when a global y-merge says every band is
    blocked somewhere else on the page. A horizontal run at such a y
    intersects no box vertically over the span, which is what makes
    row-channel traversals provably clean on that leg.
    """
    relevant = [
        b
        for b in boxes
        if x_lo is None or (b.x <= x_hi and b.x + b.w >= x_lo)  # type: ignore[operator]
    ]
    intervals = sorted((b.y - margin, b.y + b.h + margin) for b in relevant)
    return _free_gap_mids(intervals)


def _free_gap_mids(intervals: list[tuple[float, float]]) -> list[float]:
    """Merge closed intervals; midpoint of each gap, ascending order."""
    merged: list[list[float]] = []
    for lo, hi in intervals:
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return [
        (merged[i][1] + merged[i + 1][0]) / 2.0 for i in range(len(merged) - 1)
    ]


def _center(rect: Rect) -> tuple[float, float]:
    return rect.x + rect.w / 2.0, rect.y + rect.h / 2.0


def _corridor_side(corridor_x: float, rect: Rect, margin: float) -> str | None:
    """Which side of ``rect`` faces ``corridor_x`` (or None if inside).

    The corridor must lie OUTSIDE the rect's inflated x-span on BOTH
    endpoints so the boundary anchors' outward normals match the first /
    last segment directions (draw.io draws exactly the audited polyline).
    """
    if corridor_x <= rect.x - margin:
        return "left"
    if corridor_x >= rect.x + rect.w + margin:
        return "right"
    return None


def _channel_side(channel_y: float, rect: Rect, margin: float) -> str | None:
    """Which side of ``rect`` faces ``channel_y`` (or None if inside).

    Y-axis mirror of :func:`_corridor_side`: the channel must lie OUTSIDE
    the rect's inflated y-span so the boundary anchors' outward normals
    match the first / last segment directions.
    """
    if channel_y <= rect.y - margin:
        return "above"
    if channel_y >= rect.y + rect.h + margin:
        return "below"
    return None


def _candidates(
    src: Rect,
    tgt: Rect,
    boxes: Sequence[ObstacleBox],
    margin: float,
    clearance: float,
    max_corridors: int,
) -> Iterable[tuple[float, float, float, float, list[tuple[float, float]]]]:
    """Lazily yield ``(exit_x, exit_y, entry_x, entry_y, waypoints)``.

    Priority order (first CLEAN candidate wins during evaluation):
    E same-row direct, D same-column direct, A corridor Z-routes
    (nearest-first), R row-channel Z-routes along free inter-row bands,
    B exterior TOP channel, C exterior BOTTOM channel, hybrid
    corridor+channel routes H1-H4, then stepped double-corridor routes
    S. The hybrids combine a corridor descent with an exterior channel
    run: they cover layouts where BOTH the plain Z's target-row approach
    and the plain channel's endpoint-column descents are blocked. The
    stepped routes exit through one corridor AND enter through another,
    joined by a channel run -- the measured edge-35 dense-grid shape
    where every single-axis route clips some box.
    """
    src_cx, src_cy = _center(src)
    tgt_cx, tgt_cy = _center(tgt)

    # E -- same-row direct: single horizontal between facing side anchors.
    if abs(src_cy - tgt_cy) <= ROW_EPS:
        if tgt_cx >= src_cx:
            yield 1.0, 0.5, 0.0, 0.5, []
        else:
            yield 0.0, 0.5, 1.0, 0.5, []

    # D -- same-column direct: single vertical between facing anchors.
    if abs(src_cx - tgt_cx) <= COL_EPS:
        if tgt_cy >= src_cy:
            yield 0.5, 1.0, 0.5, 0.0, []
        else:
            yield 0.5, 0.0, 0.5, 1.0, []

    # Corridors: nearest to the endpoint midpoint first, bounded count.
    mid_x = (src_cx + tgt_cx) / 2.0
    corridors_raw = free_corridor_xs(boxes, margin)
    corridors = sorted(corridors_raw, key=lambda c: (abs(c - mid_x), c))[
        :max_corridors
    ]
    valid: list[tuple[float, str, str]] = []
    for corridor_x in corridors:
        src_side = _corridor_side(corridor_x, src, margin)
        tgt_side = _corridor_side(corridor_x, tgt, margin)
        if src_side is None or tgt_side is None:
            continue
        valid.append((corridor_x, src_side, tgt_side))

    # A -- corridor Z: side anchor -> corridor -> target center-y -> side.
    for corridor_x, src_side, _tgt_side in valid:
        exit_x = 0.0 if src_side == "left" else 1.0
        entry_x = 0.0 if _tgt_side == "left" else 1.0
        yield exit_x, 0.5, entry_x, 0.5, [
            (corridor_x, src_cy),
            (corridor_x, tgt_cy),
        ]

    # R -- row-channel Z: horizontal ride along a FREE ROW BAND between
    # the endpoints. Mirrors the corridor Z on the y-axis; the x-span
    # filter keeps inter-row bands usable over just the needed range in
    # dense grids where a global y-merge reports no free band at all.
    mid_y = (src_cy + tgt_cy) / 2.0
    span_lo = min(src_cx, tgt_cx)
    span_hi = max(src_cx, tgt_cx)
    channels_raw = free_channel_ys(boxes, margin, span_lo, span_hi)
    channels = sorted(channels_raw, key=lambda c: (abs(c - mid_y), c))[
        :max_corridors
    ]
    for channel_y in channels:
        src_side = _channel_side(channel_y, src, margin)
        tgt_side = _channel_side(channel_y, tgt, margin)
        if src_side is None or tgt_side is None:
            continue
        exit_y = 0.0 if src_side == "above" else 1.0
        entry_y = 0.0 if tgt_side == "above" else 1.0
        yield 0.5, exit_y, 0.5, entry_y, [
            (src_cx, channel_y),
            (tgt_cx, channel_y),
        ]

    if not boxes:
        return
    y_top = min(b.y for b in boxes) - clearance
    y_bot = max(b.y + b.h for b in boxes) + clearance

    # B -- exterior TOP channel.
    yield 0.5, 0.0, 0.5, 0.0, [(src_cx, y_top), (tgt_cx, y_top)]

    # C -- exterior BOTTOM channel.
    yield 0.5, 1.0, 0.5, 1.0, [(src_cx, y_bot), (tgt_cx, y_bot)]

    # H1/H2 -- side exit via corridor down/up to an exterior channel,
    # then across and into the target's bottom/top anchor.
    for corridor_x, src_side, _tgt_side in valid:
        exit_x = 0.0 if src_side == "left" else 1.0
        yield exit_x, 0.5, 0.5, 1.0, [
            (corridor_x, src_cy),
            (corridor_x, y_bot),
            (tgt_cx, y_bot),
        ]
    for corridor_x, src_side, _tgt_side in valid:
        exit_x = 0.0 if src_side == "left" else 1.0
        yield exit_x, 0.5, 0.5, 0.0, [
            (corridor_x, src_cy),
            (corridor_x, y_top),
            (tgt_cx, y_top),
        ]

    # H3/H4 -- bottom/top exit straight down/up to a channel, then via a
    # corridor up/down to the target's facing side anchor.
    for corridor_x, _src_side, tgt_side in valid:
        entry_x = 0.0 if tgt_side == "left" else 1.0
        yield 0.5, 1.0, entry_x, 0.5, [
            (src_cx, y_bot),
            (corridor_x, y_bot),
            (corridor_x, tgt_cy),
        ]
    for corridor_x, _src_side, tgt_side in valid:
        entry_x = 0.0 if tgt_side == "left" else 1.0
        yield 0.5, 0.0, entry_x, 0.5, [
            (src_cx, y_top),
            (corridor_x, y_top),
            (corridor_x, tgt_cy),
        ]

    # S -- stepped double-corridor via a channel: side anchor -> corridor
    # c1 -> channel run -> corridor c2 -> target side anchor. Every H1-H4
    # hybrid reuses ONE corridor and enters/exits through an endpoint
    # COLUMN, which dense grids block from both above AND below (the
    # measured edge-35 shape). Corridor verticals are provably clean;
    # exterior channels are clear of all boxes by construction; interior
    # free row bands join them when they exist.
    s_channels = [y_top, y_bot]
    s_interior = free_channel_ys(boxes, margin)
    s_channels.extend(
        sorted(s_interior, key=lambda c: (abs(c - mid_y), c))[:max_corridors]
    )
    for channel_y in s_channels:
        for c1, src_side, _ in valid:
            exit_x = 0.0 if src_side == "left" else 1.0
            for c2, _, tgt_side in valid:
                entry_x = 0.0 if tgt_side == "left" else 1.0
                yield exit_x, 0.5, entry_x, 0.5, [
                    (c1, src_cy),
                    (c1, channel_y),
                    (c2, channel_y),
                    (c2, tgt_cy),
                ]


def plan_route(
    src: Rect,
    tgt: Rect,
    src_id: str,
    tgt_id: str,
    boxes: Sequence[ObstacleBox],
    *,
    tol: float,
    margin: float,
    clearance: float,
    max_corridors: int,
) -> Route:
    """Plan the canonical obstacle-clean route from ``src`` to ``tgt``.

    Candidates are evaluated lazily in priority order with early-exit on
    the first zero-hit route; waypoints are integer-rounded BEFORE the
    hit count so ``clean``/``hits`` describe exactly what gets written.
    When nothing is clean, the best-effort route minimizes
    ``(hits, total_length, priority)`` and is returned with ``clean=False``
    -- the edge is never dropped.
    """
    exempt = (src_id, tgt_id)
    best_key: tuple[int, float, int] | None = None
    best: Route | None = None
    for priority, (exit_x, exit_y, entry_x, entry_y, waypoints) in enumerate(
        _candidates(src, tgt, boxes, margin, clearance, max_corridors)
    ):
        points = [(round(x), round(y)) for x, y in waypoints]
        src_ax = src.x + exit_x * src.w
        src_ay = src.y + exit_y * src.h
        tgt_ax = tgt.x + entry_x * tgt.w
        tgt_ay = tgt.y + entry_y * tgt.h
        polyline = [(src_ax, src_ay), *points, (tgt_ax, tgt_ay)]
        hits = polyline_hit_count(polyline, boxes, exempt, tol)
        if hits == 0:
            return Route(exit_x, exit_y, entry_x, entry_y, points, True, 0)
        length = sum(
            math.dist(polyline[i], polyline[i + 1])
            for i in range(len(polyline) - 1)
        )
        key = (hits, length, priority)
        if best_key is None or key < best_key:
            best_key = key
            best = Route(exit_x, exit_y, entry_x, entry_y, points, False, hits)
    if best is not None:
        return best
    # Degenerate: no candidates at all (empty obstacle set AND misaligned
    # endpoints) -- emit the neutral center-to-center route.
    return Route(0.5, 0.5, 0.5, 0.5, [], True, 0)
