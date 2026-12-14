# SPDX-License-Identifier: MPL-2.0
"""T3: drawio XML normalization + dependency-free SVG rendering.

The diagrammer sidecar emits bare mxCell fragments (named mxStyle definitions
+ cells, no wrapper); a valid .drawio artifact needs the full mxfile/mxGraphModel/root
document, and the review panel needs an SVG preview. The sidecar has NO
server-side export endpoint, so both are produced here.
Malformed model output (unclosed/mismatched tags, fences, bare '&') goes through
:func:`repair_mxgraph_xml` before being declared invalid.
"""

from __future__ import annotations

import html
import logging
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import NamedTuple

from services.diagram_routing import (
    CHANNEL_CLEARANCE_PX,
    MAX_CORRIDOR_CANDIDATES,
    ROUTER_MARGIN_PX,
    ObstacleBox,
    Rect,
    Route,
    plan_route,
    segment_hits_box,
)

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------------------
# Style expansion / document normalization
# ---------------------------------------------------------------------------


def expand_style(style: str, definitions: dict[str, str]) -> str:
    """Expand named-style tokens and de-duplicate key=value tokens.

    Bare tokens (no "=") that name a definition are replaced by the
    definition string (which itself may contain ";"); unknown bare tokens
    pass through unchanged. For key=value tokens only the LAST occurrence of
    each key survives (draw.io reads last-wins; emit clean XML).
    """
    expanded: list[str] = []
    for token in style.split(";"):
        if not token.strip():
            continue
        if "=" in token:
            expanded.append(token)
        elif token in definitions:
            expanded.extend(t for t in definitions[token].split(";") if t.strip())
        else:
            expanded.append(token)

    # Last-wins dedup for k=v keys; positions keep the first occurrence.
    result: list[str] = []
    key_index: dict[str, int] = {}
    for token in expanded:
        if "=" in token:
            key = token.split("=", 1)[0]
            if key in key_index:
                result[key_index[key]] = token
            else:
                key_index[key] = len(result)
                result.append(token)
        else:
            result.append(token)
    return ";".join(result)


def collect_style_definitions(root_element: ET.Element) -> dict[str, str]:
    """Map mxStyle name -> value across the fragment (later wins)."""
    definitions: dict[str, str] = {}
    for elem in root_element.iter():
        tag = elem.tag
        if isinstance(tag, str) and tag.split("}")[-1] == "mxStyle":
            name = elem.get("name")
            value = elem.get("value")
            if name is not None and value is not None:
                definitions[name] = value
    return definitions


# ---------------------------------------------------------------------------
# Structural repair (local-model drift)
# ---------------------------------------------------------------------------

# Any token we must not disturb: comments, CDATA, processing instructions —
# plus open/close/self-closing element tags. Attribute values may contain '>'
# inside quotes; the quoted-span alternation respects that.
_XML_TOKEN_RE = re.compile(
    r"<!--.*?-->"
    r"|<!\[CDATA\[.*?\]\]>"
    r"|<\?.*?\?>"
    r"|</?[A-Za-z_][\w.:-]*(?:[^>\"']|\"[^\"]*\"|'[^']*')*/?>",
    re.DOTALL,
)

# '&' not starting one of the five predefined entities or a numeric one —
# bare ampersands are the classic label-content breakage ("R&D", "A & B").
_BARE_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos);|#\d+;|#x[0-9a-fA-F]+;)")


def repair_mxgraph_xml(xml: str) -> str:
    """Best-effort structural repair of model-emitted diagram XML.

    Local diagrammers drift in ways that break ``xml.etree`` parsing but that
    drawio itself would tolerate: markdown code fences around the payload,
    chat prose before/after the markup, trailing partial tags, unclosed
    elements, mismatched or stray close tags, and bare '&' in labels. This
    fixes exactly those and nothing else — text content, attributes, tag
    order and nesting intent pass through byte-identical otherwise.

    Raises ``ValueError`` when no element-tag content survives (nothing
    XML-like to repair); the caller then reports the ORIGINAL parse error.
    """
    s = xml.strip()
    # Markdown fences around the payload.
    if s.startswith("```"):
        s = re.sub(r"^```[^\n]*\n?", "", s)
        s = re.sub(r"\n?```\s*$", "", s).strip()
    # Chat prose BEFORE the first '<' is never diagram content.
    first_lt = s.find("<")
    if first_lt < 0:
        raise ValueError("no xml-like content to repair")
    if first_lt > 0 and s[:first_lt].strip():
        s = s[first_lt:]
    # Everything after the final '>' (trailing prose / partial tag) is junk.
    last_gt = s.rfind(">")
    if last_gt < 0:
        raise ValueError("no xml-like content to repair")
    s = s[: last_gt + 1]

    out: list[str] = []
    stack: list[str] = []
    pos = 0
    saw_element = False
    for match in _XML_TOKEN_RE.finditer(s):
        token = match.group(0)
        out.append(_BARE_AMP_RE.sub("&amp;", s[pos : match.start()]))
        pos = match.end()
        # Comments / CDATA / PIs pass through verbatim.
        if token[1] in "!?":
            out.append(token)
            continue
        saw_element = True
        # Bare '&' inside a tag (attribute values) is escaped in place.
        token = _BARE_AMP_RE.sub("&amp;", token)
        name_match = re.match(r"</?([A-Za-z_][\w.:-]*)", token)
        name = name_match.group(1) if name_match else ""
        if token.startswith("</"):
            if name in stack:
                # Pop intermediates (implicitly close them) until the
                # matching opener; then emit the close tag.
                while stack:
                    open_name = stack.pop()
                    if open_name == name:
                        break
                    out.append(f"</{open_name}>")
                out.append(f"</{name}>")
            # else: stray close tag with no open counterpart — drop it.
        elif token.endswith("/>"):
            out.append(token)  # self-closing: nothing to balance
        else:
            stack.append(name)
            out.append(token)
    out.append(_BARE_AMP_RE.sub("&amp;", s[pos:]))
    # Close any elements left open, innermost first.
    for open_name in reversed(stack):
        out.append(f"</{open_name}>")
    if not saw_element:
        raise ValueError("no xml-like content to repair")
    return "".join(out)


def _try_repair(xml: str, original_error: ET.ParseError) -> str:
    """Structurally repair ``xml``, or re-raise the ORIGINAL parse error.

    The user-facing message always names the first failure; repair success
    is silent (the repaired string is returned for the caller to validate
    in its own parsing context and use).
    """
    try:
        return repair_mxgraph_xml(xml)
    except ValueError:
        raise ValueError(
            f"unparseable diagram xml: {original_error}"
        ) from original_error


def _has_geometry_child(cell: ET.Element) -> bool:
    return any(
        isinstance(tag, str)
        and tag.split("}")[-1] == "mxGeometry"
        and child.get("as") == "geometry"
        for tag, child in ((c.tag, c) for c in cell)
    )


def _lift_geometry_to_child(cell: ET.Element) -> bool:
    """Convert attribute-form geometry into a proper ``<mxGeometry>`` child.

    LLM-emitted fragments often carry geometry as plain mxCell attributes
    (``x="60" y="240" w="66" h="78"``). draw.io's codec only reads geometry
    from an ``<mxGeometry as="geometry">`` child element — attribute-form
    cells decode with degenerate bounds, so shapes never paint their stencil
    artwork (no AWS logos) and the layout collapses. Move whatever geometry
    attributes exist onto a generated child element (``w``/``h`` map to
    ``width``/``height``). Returns True when the cell was modified.
    """
    if _has_geometry_child(cell):
        return False
    present = {
        k: cell.attrib.pop(k)
        for k in ("x", "y", "w", "h", "width", "height")
        if k in cell.attrib
    }
    if not present:
        return False
    geo = ET.SubElement(cell, "mxGeometry")
    geo.set("as", "geometry")
    for src, dst in (("x", "x"), ("y", "y")):
        if src in present:
            geo.set(dst, present[src])
    width = present.get("width") or present.get("w")
    height = present.get("height") or present.get("h")
    if width is not None:
        geo.set("width", width)
    if height is not None:
        geo.set("height", height)
    return True


def _cell_geometry(cell: ET.Element) -> tuple[float, float, float, float] | None:
    """Return (x, y, w, h) for a cell's geometry child, or None if absent."""
    geo = next(
        (
            c
            for c in cell
            if isinstance(c.tag, str)
            and c.tag.split("}")[-1] == "mxGeometry"
            and c.get("as") == "geometry"
        ),
        None,
    )
    if geo is None:
        return None
    try:
        return (
            float(geo.get("x", 0) or 0),
            float(geo.get("y", 0) or 0),
            float(geo.get("width", 0) or 0),
            float(geo.get("height", 0) or 0),
        )
    except ValueError:
        return None


# FLOOR for the vertical reserve below bottom-positioned labels: labels
# render BELOW the icon and overflow the cell's declared height; short
# labels reserve this many px so they never land on the next icon (longer
# wrapped labels get a dynamically estimated reserve -- see
# _estimate_label_reserve).
_LABEL_RESERVE_PX = 56.0

# Minimum horizontal gap between column x-origins of bottom-labelled icons
# in the same parent: labels at fontSize=14 run 150-200px wide, so columns
# closer than this bleed into each other horizontally.
_MIN_COL_GAP_PX = 220.0

# Label-box width (px) forced onto bottom-labelled icon styles: labels
# center on the icon (align=center), so the footprint is +/-80px -- with
# column centers >=220px apart (_MIN_COL_GAP_PX) that leaves >=60px of
# clearance between neighbouring label boxes.
_LABEL_WIDTH_PX = 160.0

# Column-alignment tolerance for OVERLAP-BASED column grouping: a
# bottom-labelled icon joins the current column while its x-origin sits
# within this many px past the column's nominal width extent; beyond it a
# fresh column starts. Merges near-miss LLM columns (e.g. x=260 vs x=340,
# which the historical round(x/40) bucketing split) while keeping genuine
# 220px-pitch columns apart.
_COL_ALIGN_EPS_PX = 120.0


# Padding (px) added on the RIGHT and BOTTOM sides when a container/group
# rect is grown by _contain_icons_in_containers so the outline sits just
# outside the enclosed icon/label boxes instead of flush against them.
_CONTAINER_PAD_PX = 24.0


def _is_bottom_label_icon(cell: ET.Element) -> bool:
    """True for AWS resource icons whose label sits below the glyph."""
    if cell.get("edge") == "1":
        return False
    style = cell.get("style", "")
    return (
        "verticalLabelPosition=bottom" in style
        and "shape=mxgraph.aws4.resourceIcon" in style
    )


def _normalize_bottom_label_styles(root_element: ET.Element) -> bool:
    """Add ``whiteSpace=wrap`` / ``labelWidth`` to bottom-label icon styles.

    Long ``<br>`` label segments render at natural width and bleed into
    neighbouring columns even when the inter-column spacing pass works.
    Wrapping each label in a fixed-width box (see ``_LABEL_WIDTH_PX``)
    keeps it inside its own lane. Model-supplied token values are
    preserved; missing tokens are appended at most once, so running the
    pass twice never duplicates style tokens. Returns True when any
    style was modified.
    """
    changed = False
    for cell in root_element.iter("mxCell"):
        if not _is_bottom_label_icon(cell):
            continue
        style = cell.get("style", "")
        keys = {
            token.split("=", 1)[0].strip()
            for token in style.split(";")
            if "=" in token
        }
        additions = []
        if "whiteSpace" not in keys:
            additions.append("whiteSpace=wrap")
        if "labelWidth" not in keys:
            additions.append(f"labelWidth={int(_LABEL_WIDTH_PX)}")
        if not additions:
            continue
        tokens = [t for t in style.split(";") if t.strip()]
        cell.set("style", ";".join(tokens + additions))
        changed = True
    return changed


def _estimate_label_reserve(cell: ET.Element) -> float:
    """Vertical px to reserve below a cell for its bottom-positioned label.

    Estimates the wrapped label height from the style font-size /
    label-width tokens and the cell text: chars-per-line ~=
    ``label_width / (font_size * 0.52)``, lines counted from the
    ``<br>``/newline-separated segments, line-height factor 1.2 plus 8px
    padding. The result never drops below the ``_LABEL_RESERVE_PX`` floor,
    so short-label behaviour stays byte-identical to the fixed reserve.
    """
    style = style_dict(cell.get("style", ""))
    try:
        font_size = float(style.get("fontSize", "14"))
    except ValueError:
        font_size = 14.0
    raw_width = style.get("labelWidth", "")
    try:
        label_width = float(raw_width) if raw_width else _LABEL_WIDTH_PX
    except ValueError:
        label_width = _LABEL_WIDTH_PX
    chars_per_line = max(8, int(label_width / (font_size * 0.52)))
    text = _sanitize_label(cell.get("value", "") or "")
    lines = sum(
        max(1, (len(seg) + chars_per_line - 1) // chars_per_line)
        for seg in text.split("\n")
        if seg.strip()
    )
    if lines == 0:
        lines = 1
    estimated = lines * font_size * 1.2 + 8.0
    return max(_LABEL_RESERVE_PX, estimated)


def _absolute_offset_maps(
    root_element: ET.Element,
) -> tuple[dict[str, tuple[float, float]], dict[str, str]]:
    """Per-cell parent id and accumulated ABSOLUTE (x, y) origin.

    Walks each cell's parent chain summing geometry offsets so icons in
    nested containers can be compared in one coordinate frame. Cyclic
    parent references degrade gracefully (chain stops at the first repeat).
    """
    rel_geo: dict[str, tuple[float, float]] = {}
    parent_of: dict[str, str] = {}
    for cell in root_element.iter("mxCell"):
        cid = cell.get("id", "")
        parent_of[cid] = cell.get("parent") or ""
        geo = _cell_geometry(cell)
        if geo is not None:
            rel_geo[cid] = (geo[0], geo[1])

    def _abs(cid: str) -> tuple[float, float]:
        x = 0.0
        y = 0.0
        seen: set[str] = set()
        cur = cid
        while cur and cur not in seen:
            seen.add(cur)
            off = rel_geo.get(cur)
            if off is not None:
                x += off[0]
                y += off[1]
            cur = parent_of.get(cur, "")
        return x, y

    origins = {cid: _abs(cid) for cid in parent_of}
    return origins, parent_of


def _separate_overlapping_icons(root_element: ET.Element) -> bool:
    """Push bottom-labelled icons apart so their labels never overlap.

    LLM-emitted geometry frequently stacks 78px icons only ~62px (or less)
    apart vertically AND emits near-miss columns: two lanes meant to align
    land 15-20px (or up to ~120px) apart, so the historical
    ``(parent, round(x/40))`` bucketing split them into DIFFERENT columns
    and neither the vertical push nor the horizontal widening ever saw
    them as one lane. Column grouping is now OVERLAP-BASED on absolute
    coordinates: candidates are sorted by x-origin and a fresh column
    starts once an icon sits beyond ``_COL_ALIGN_EPS_PX`` past the current
    column's extent; the column's MINIMUM x-origin is its canonical x.
    The vertical pass buckets by ``(parent, canonical_column)`` instead of
    the fixed 40px rounding, walking same-column icon pairs top-to-bottom
    and enforcing a minimum vertical gap that reserves room for the label
    block (dynamic reserve via _estimate_label_reserve, floored at
    _LABEL_RESERVE_PX). The widening pass then enforces the _MIN_COL_GAP_PX
    inter-lane gap on the distinct ABSOLUTE x-lanes across ALL parents, so
    near-miss columns in different containers (the measured live shape:
    icon @x=260 in the page layer vs icon @x=340 nested in a subnet) are
    separated too. Coordinates are written back relative to each cell's
    parent. Deterministic and idempotent: a second pass finds every lane
    already >=_MIN_COL_GAP_PX apart and changes nothing. Returns True when
    any geometry was modified.
    """
    # Collect bottom-label icons with geometry, in absolute coordinates.
    raw: list[tuple[ET.Element, tuple[float, float, float, float]]] = []
    for cell in root_element.iter("mxCell"):
        if not _is_bottom_label_icon(cell):
            continue
        geo = _cell_geometry(cell)
        if geo is None:
            continue
        raw.append((cell, geo))
    if not raw:
        return False
    origins, _parent_of = _absolute_offset_maps(root_element)
    records: list[
        tuple[ET.Element, tuple[float, float, float, float], float, float]
    ] = []
    for cell, geo in raw:
        ax, ay = origins.get(cell.get("id", ""), (0.0, 0.0))
        records.append((cell, geo, ax, ay))

    changed = False

    # --- Overlap-based column grouping on absolute x ---------------------
    # Sort by (x, y, id); sweep left-to-right joining the CURRENT column
    # while the icon starts within _COL_ALIGN_EPS_PX of the column's
    # extent (canonical min x + widest member width), else open a new one.
    ordered = sorted(records, key=lambda r: (r[2], r[3], r[0].get("id", "")))
    columns: list[list[tuple[ET.Element, tuple[float, float, float, float], float, float]]] = []
    col_meta: list[tuple[float, float]] = []  # (canonical_min_x, max_right)
    for rec in ordered:
        _cell, geo, ax, _ay = rec
        right = ax + geo[2]
        if columns:
            canon, max_right = col_meta[-1]
            if ax < canon + _COL_ALIGN_EPS_PX + geo[2]:
                columns[-1].append(rec)
                col_meta[-1] = (canon, max(max_right, right))
                continue
        columns.append([rec])
        col_meta.append((ax, right))

    # --- Vertical pass: (parent, canonical column) buckets ----------------
    from collections import defaultdict

    buckets: dict[tuple[str, float], list[ET.Element]] = defaultdict(list)
    for col_index, members in enumerate(columns):
        canon = col_meta[col_index][0]
        for cell, _geo, _ax, _ay in members:
            buckets[(cell.get("parent") or "", canon)].append(cell)

    for cells in buckets.values():
        if len(cells) < 2:
            continue
        # Sort top-to-bottom by current y.
        def _y(cell: ET.Element) -> float:
            geo = _cell_geometry(cell)
            return geo[1] if geo else 0.0

        cells.sort(key=_y)
        for upper, lower in zip(cells, cells[1:]):
            g_up = _cell_geometry(upper)
            g_lo = _cell_geometry(lower)
            if g_up is None or g_lo is None:
                continue
            up_x, up_y, up_w, up_h = g_up
            lo_x, lo_y, lo_w, lo_h = g_lo
            needed = up_y + up_h + _estimate_label_reserve(upper)
            if lo_y < needed:
                lower_geo = next(
                    c
                    for c in lower
                    if isinstance(c.tag, str)
                    and c.tag.split("}")[-1] == "mxGeometry"
                    and c.get("as") == "geometry"
                )
                lower_geo.set("y", str(int(needed)))
                changed = True

    # --- Horizontal widening on distinct ABSOLUTE x-lanes -----------------
    # Labels at fontSize=14 can be 150-200px wide; lanes closer than
    # _MIN_COL_GAP_PX cause horizontal bleed. Lanes are computed on
    # ABSOLUTE x across all parents (near-miss columns in different
    # containers collide in the rendered page even when their relative
    # origins differ), processed left-to-right so EVERY consecutive gap
    # reaches the minimum. Each icon shifts by its lane's delta, written
    # back in parent-relative coordinates.
    lane_targets = _widened_lane_positions(rec[2] for rec in records)

    for cell, geo, ax, ay in records:
        final_abs = lane_targets.get(ax)
        if final_abs is None or abs(final_abs - ax) < 1e-9:
            continue
        delta = final_abs - ax
        geo_elem = next(
            (
                c
                for c in cell
                if isinstance(c.tag, str)
                and c.tag.split("}")[-1] == "mxGeometry"
                and c.get("as") == "geometry"
            ),
            None,
        )
        if geo_elem is None:
            # Defensive: geometry only reachable via attributes cannot be
            # rewritten here (callers lift attributes first, so this never
            # fires in practice).
            continue
        try:
            rel_x = float(geo_elem.get("x", "0") or 0)
        except ValueError:
            rel_x = geo[0]
        geo_elem.set("x", str(int(rel_x + delta)))
        changed = True

    return changed


# ---------------------------------------------------------------------------
# Container-border label clearance (pass + shared audit geometry)
#
# Wide (160px) bottom labels of icons sitting near/outside a container edge
# reach back across the container OUTLINE (the measured live shape: the
# ElastiCache icon outside the VPC frame with its label spanning [219,379]
# piercing the border at x=240). The pass nudges such icons horizontally
# so the label clears every border segment; the audit reports any residual
# violation with kind "cborder". BOTH share the border geometry helpers
# below (single source of truth), so pass-clean implies audit-clean.
# ---------------------------------------------------------------------------

# Extra px of clearance beyond the border line after a nudge.
_BORDER_CLEARANCE_EPS_PX = 2.0

# Hard cap on a single nudge (px): beyond this the layout intent is lost
# and the pass leaves the icon alone (logged, never crashes).
_MAX_BORDER_NUDGE_PX = 160.0


def _is_container_style(style: str) -> bool:
    """Style-marker container rule (a): ``container=1`` or group shape."""
    return "container=1" in style or "shape=mxgraph.aws4.group" in style


# Nominal AWS service-icon footprint (px): aws4 resourceIcon cells render
# 78x78 and every genuine icon square in the corpus obeys it.
_ICON_SIZE_PX = 78.0

# Structural container minimum span (px): a child-bearing cell must cover
# at least TWO icon footprints in width or height to count as a container --
# a genuine service icon is 78x78 and can never qualify.
_CONTAINER_MIN_SPAN_PX = 2.0 * _ICON_SIZE_PX

# Structural container minimum AREA (px^2): TWO icon footprints by area
# (2 * 78^2). Catches compact subnet frames (e.g. 132x104 pubsubnet boxes
# that clear neither single-dimension span threshold) while a genuine
# 78x78 icon square (6084 px^2) stays far below it.
_CONTAINER_MIN_AREA_PX2 = 2.0 * _ICON_SIZE_PX ** 2


def _child_vertex_ids(root_element: ET.Element) -> dict[str, list[str]]:
    """``{cell_id: [child vertex ids]}`` feeding the structural container rule.

    A child vertex of a candidate cell is EITHER parent-linked (its
    ``parent`` attribute names the candidate) OR geometrically contained
    (a non-edge vertex whose ABSOLUTE origin lands strictly inside the
    candidate's absolute rect). The geometric branch catches LLM-emitted
    subnet/group boxes drawn FLAT -- all cells siblings under ``"1"`` with
    icons merely sitting inside the box outline -- which is the common
    real-world shape of generated artifacts. Sorted, deduplicated child
    lists keep iteration deterministic.
    """
    cells = [_Cell(elem) for elem in root_element.iter("mxCell")]
    by_id = {cell.id: cell for cell in cells if cell.id}
    origins = {cell.id: cell.abs_origin(by_id) for cell in cells}
    children: dict[str, set[str]] = {}
    for cid, cell in by_id.items():
        if cell.is_edge or cid in ("0", "1"):
            continue
        if cell.parent and cell.parent in by_id:
            children.setdefault(cell.parent, set()).add(cid)
    for cand_id, cand in by_id.items():
        if cand.is_edge or cand_id in ("0", "1") or cand.w <= 0 or cand.h <= 0:
            continue
        cx, cy = origins[cand_id]
        for vid, vertex in by_id.items():
            if vid == cand_id or vertex.is_edge or vid in ("0", "1"):
                continue
            if vertex.w <= 0 or vertex.h <= 0:
                continue
            vx, vy = origins[vid]
            if cx < vx < cx + cand.w and cy < vy < cy + cand.h:
                children.setdefault(cand_id, set()).add(vid)
    return {cid: sorted(ids) for cid, ids in sorted(children.items())}


def _is_container_cell(
    elem: ET.Element, children_by_id: Mapping[str, Sequence[str]]
) -> bool:
    """True when ``elem`` is a CONTAINER -- i.e. NEVER an icon obstacle.

    Two independent rules (shared by every obstacle/exclusion site so the
    router pass and the audit stay consistent):

    (a) STYLE markers: ``container=1`` or ``shape=mxgraph.aws4.group``
        (:func:`_is_container_style`), the historical detection rule.
    (b) STRUCTURE: the cell has >=1 child vertex (see
        :func:`_child_vertex_ids`) AND its geometry spans at least two
        icon-sized footprints -- ``_CONTAINER_MIN_SPAN_PX`` in width or
        height, or ``_CONTAINER_MIN_AREA_PX2`` by area. A genuine AWS
        service icon NEVER contains child vertices, so this catches
        LLM-emitted subnet boxes regardless of their style strings.
    """
    if _is_container_style(elem.get("style", "")):
        return True
    if elem.get("edge") == "1":
        return False
    children = children_by_id.get(elem.get("id", ""))
    if not children:
        return False
    cell = _Cell(elem)
    return (
        cell.w >= _CONTAINER_MIN_SPAN_PX
        or cell.h >= _CONTAINER_MIN_SPAN_PX
        or cell.w * cell.h >= _CONTAINER_MIN_AREA_PX2
    )


def container_border_rects(
    root_element: ET.Element,
) -> list[tuple[str, float, float, float, float]]:
    """Absolute ``(id, x, y, w, h)`` border rect of every container/group cell.

    Uses the same classification as :func:`_collect_obstacle_boxes`
    (:func:`_is_container_cell`: style markers OR structural containment);
    coordinates are resolved through the parent-chain walk so nested
    containers land in the page frame. Sorted by id for deterministic
    iteration.
    """
    children_by_id = _child_vertex_ids(root_element)
    cells = [_Cell(elem) for elem in root_element.iter("mxCell")]
    by_id = {cell.id: cell for cell in cells if cell.id}
    origins = {cell.id: cell.abs_origin(by_id) for cell in cells}
    rects: list[tuple[str, float, float, float, float]] = []
    for elem in root_element.iter("mxCell"):
        if not _is_container_cell(elem, children_by_id):
            continue
        cell = by_id.get(elem.get("id", ""))
        if cell is None or cell.is_edge or cell.w <= 0 or cell.h <= 0:
            continue
        ax, ay = origins[cell.id]
        rects.append((cell.id, ax, ay, cell.w, cell.h))
    rects.sort(key=lambda item: item[0])
    return rects


def label_crosses_container_border(
    label_box: tuple[float, float, float, float],
    border: tuple[float, float, float, float],
) -> bool:
    """True when a label box intersects ANY of the container's 4 outline edges.

    The FILLED area is NOT an obstacle -- icons/labels legitimately sit
    INSIDE containers. Only the four outline segments count: the vertical
    lines at ``x = bx`` / ``x = bx + bw`` (threatened when the container's
    y-span overlaps the label's y-band) and the horizontal lines at
    ``y = by`` / ``y = by + bh`` (threatened when they fall strictly inside
    the label's y-band while the label overlaps the container's x-span).
    """
    lx, ly, lw, lh = label_box
    bx, by, bw, bh = border
    if by < ly + lh and ly < by + bh:  # vertical border lines threaten
        if lx < bx < lx + lw or lx < bx + bw < lx + lw:
            return True
    if lx < bx + bw and bx < lx + lw:  # horizontal border lines threaten
        if ly < by < ly + lh or ly < by + bh < ly + lh:
            return True
    return False


def _forbidden_lx_intervals(
    label_box: tuple[float, float, float, float],
    borders: Sequence[tuple[str, float, float, float, float]],
) -> list[tuple[float, float]]:
    """Open x-intervals of the label's LEFT edge that pierce some border.

    Analytic mirror of :func:`label_crosses_container_border`: for every
    threatened vertical line at ``X`` the crossing window for the left
    edge is ``(X - lw, X)``; for every threatened horizontal line it is
    ``(bx - lw, bx + bw)``. Used only by the nudge pass to compute the
    minimal clearance deltas.
    """
    lx, ly, lw, lh = label_box
    intervals: list[tuple[float, float]] = []
    for _cid, bx, by, bw, bh in borders:
        if by < ly + lh and ly < by + bh:  # vertical lines threaten
            intervals.append((bx - lw, bx))
            intervals.append((bx + bw - lw, bx + bw))
        if lx < bx + bw and bx < lx + lw:  # horizontal lines threaten
            if ly < by < ly + lh or ly < by + bh < ly + lh:
                intervals.append((bx - lw, bx + bw))
    return intervals


def _clear_delta_for_direction(
    label_box: tuple[float, float, float, float],
    borders: Sequence[tuple[str, float, float, float, float]],
    direction: int,
) -> int | None:
    """Minimal integer px shift clearing the border chain in ``direction``.

    ``direction`` +1 shifts RIGHT (left edge past the blocked chain's
    upper bound + eps), -1 shifts LEFT (left edge below the chain's lower
    bound - eps). Returns 0 when the label already clears every border.
    """
    lx, _ly, _lw, _lh = label_box
    intervals = _forbidden_lx_intervals(label_box, borders)
    containing = [(lo, hi) for lo, hi in intervals if lo < lx < hi]
    if not containing:
        return 0
    # Merge transitively: the label must jump the WHOLE blocked run.
    chain_lo = min(lo for lo, _hi in containing)
    chain_hi = max(hi for _lo, hi in containing)
    grew = True
    while grew:
        grew = False
        for lo, hi in intervals:
            if lo < chain_hi and chain_lo < hi:
                nlo, nhi = min(chain_lo, lo), max(chain_hi, hi)
                if (nlo, nhi) != (chain_lo, chain_hi):
                    chain_lo, chain_hi = nlo, nhi
                    grew = True
    if direction > 0:
        return int(math.ceil(chain_hi + _BORDER_CLEARANCE_EPS_PX - lx))
    return int(math.floor(chain_lo - _BORDER_CLEARANCE_EPS_PX - lx))


def _free_runway(
    label_box: tuple[float, float, float, float],
    obstacles: Sequence[ObstacleBox],
    direction: int,
    delta: float,
) -> float:
    """Clear runway (px) beyond the shifted label box in ``direction``.

    Distance to the NEAREST obstacle box overlapping the label's y-band on
    the far side; unbounded (huge) when nothing sits there. Only used as a
    deterministic tie-breaker between equal-magnitude shift candidates.
    """
    lx, ly, lw, lh = label_box
    new_left = lx + delta
    new_right = new_left + lw
    best: float | None = None
    for ob in obstacles:
        if not (ob.y < ly + lh and ly < ob.y + ob.h):
            continue
        if direction > 0 and ob.x >= new_right - 1e-9:
            gap = ob.x - new_right
        elif direction < 0 and ob.x + ob.w <= new_left + 1e-9:
            gap = new_left - (ob.x + ob.w)
        else:
            continue
        if best is None or gap < best:
            best = gap
    return 1e9 if best is None else best


def _widened_lane_positions(xs: Iterable[float]) -> dict[float, float]:
    """Left-to-right min-gap enforcement over distinct absolute x-lanes.

    Shared by the separation pass and the border-clearance cascade: each
    lane keeps its position unless the previous finalized lane pushes it
    right by the deficit needed to restore ``_MIN_COL_GAP_PX`` (the
    cascade pattern -- movement only ever propagates RIGHTWARD).
    """
    targets: dict[float, float] = {}
    prev_final: float | None = None
    for x in sorted(set(xs)):
        final_x = x if prev_final is None else max(x, prev_final + _MIN_COL_GAP_PX)
        targets[x] = final_x
        prev_final = final_x
    return targets


def _bottom_label_records(
    root_element: ET.Element,
) -> list[tuple[ET.Element, tuple[float, float, float, float], float, float,
              tuple[float, float, float, float]]]:
    """Every bottom-label icon as ``(cell, rel_geo, abs_x, abs_y, label_box)``.

    Label geometry mirrors :func:`_collect_obstacle_boxes` exactly (width
    centered on the icon, top edge 4px below the icon bottom, reserve
    height from :func:`_estimate_label_reserve`). Sorted by cell id for
    deterministic processing.
    """
    origins, _parent_of = _absolute_offset_maps(root_element)
    records: list[
        tuple[ET.Element, tuple[float, float, float, float], float, float,
              tuple[float, float, float, float]]
    ] = []
    for elem in root_element.iter("mxCell"):
        if not _is_bottom_label_icon(elem):
            continue
        geo = _cell_geometry(elem)
        if geo is None:
            continue
        ax, ay = origins.get(elem.get("id", ""), (0.0, 0.0))
        raw_width = style_dict(elem.get("style", "")).get("labelWidth", "")
        try:
            lw = float(raw_width) if raw_width else _LABEL_WIDTH_PX
        except ValueError:
            lw = _LABEL_WIDTH_PX
        lh = _estimate_label_reserve(elem)
        label_box = (ax + geo[2] / 2.0 - lw / 2.0, ay + geo[3] + 4.0, lw, lh)
        records.append((elem, geo, ax, ay, label_box))
    records.sort(key=lambda rec: rec[0].get("id", ""))
    return records


def _clear_container_border_labels(root_element: ET.Element) -> bool:
    """Nudge border-piercing bottom-label icons clear of container outlines.

    For every container/group cell the four OUTLINE segments are computed
    (shared helpers :func:`container_border_rects` +
    :func:`label_crosses_container_border`, identical geometry to the
    audit's "cborder" check). Each bottom-label icon whose label box
    crosses a border shifts horizontally AWAY from it by the minimal
    delta (+2px eps) that clears the whole blocked run; the direction with
    more free runway wins equal-magnitude ties. The lane cascade
    (:func:`_widened_lane_positions`, shared with the separation pass)
    then enforces ``_MIN_COL_GAP_PX`` across ALL bottom-label lanes, so a
    nudge that would crowd a neighbouring column shifts the whole affected
    column group rightward by the deficit instead. Nudges beyond
    ``_MAX_BORDER_NUDGE_PX`` are refused; icons that cannot be cleared are
    left as-is with a warning (never crashes). Writes only on actual
    change, so a second normalize is a byte-identical no-op.
    """
    borders = container_border_rects(root_element)
    if not borders:
        return False
    all_records = _bottom_label_records(root_element)
    if not all_records:
        return False
    crossed = [
        rec
        for rec in all_records
        if any(label_crosses_container_border(rec[4], rect[1:]) for rect in borders)
    ]
    if not crossed:
        return False
    obstacles = _collect_obstacle_boxes(root_element)

    # Per-icon minimal shift candidates (deterministic ranking).
    deltas: dict[str, int] = {}
    for cell, _geo, _ax, _ay, label_box in crossed:
        cid = cell.get("id", "")
        candidates: list[tuple[float, float, int]] = []
        for direction in (1, -1):
            delta = _clear_delta_for_direction(label_box, borders, direction)
            if delta is None or delta == 0:
                continue
            if (direction > 0 and delta < 0) or (direction < 0 and delta > 0):
                continue
            if abs(delta) > _MAX_BORDER_NUDGE_PX:
                continue
            runway = _free_runway(label_box, obstacles, direction, delta)
            candidates.append((-float(abs(delta)), -runway, delta))
        if not candidates:
            logger.warning(
                "diagram_render: icon %s label crosses a container border "
                "but no shift within %gpx resolves it -- left as-is",
                cid,
                _MAX_BORDER_NUDGE_PX,
            )
            continue
        candidates.sort(key=lambda item: item)
        deltas[cid] = candidates[0][2]
    if not deltas:
        return False

    # Apply + validate over ALL lanes (the cascade may move untouched
    # columns too), dropping (with a warning) any crossed icon whose final
    # position still crosses a border after the widening.
    finals: dict[str, float] = {}
    for _attempt in range(len(crossed) + 2):
        active = {cid: d for cid, d in deltas.items() if d != 0}
        new_xs = [
            ax + active.get(cell.get("id", ""), 0)
            for cell, _geo, ax, _ay, _lb in all_records
        ]
        if not active:
            finals = {
                cell.get("id", ""): ax
                for cell, _geo, ax, _ay, _lb in all_records
            }
            break
        targets = _widened_lane_positions(new_xs)
        finals = {
            cell.get("id", ""): targets[nx]
            for (cell, _geo, _ax, _ay, _lb), nx in zip(all_records, new_xs)
        }
        unresolved = []
        for cell, _geo, ax, _ay, label_box in crossed:
            cid = cell.get("id", "")
            delta = finals[cid] - ax
            if delta == 0:
                continue
            moved = (
                label_box[0] + delta,
                label_box[1],
                label_box[2],
                label_box[3],
            )
            if any(
                label_crosses_container_border(moved, rect[1:])
                for rect in borders
            ):
                unresolved.append(cid)
        if not unresolved:
            break
        for cid in unresolved:
            logger.warning(
                "diagram_render: icon %s label still crosses a container "
                "border after the minimal shift -- left as-is",
                cid,
            )
            deltas[cid] = 0

    # Write back (parent-relative coordinates), only on actual change.
    changed = False
    for cell, geo, ax, _ay, _label_box in all_records:
        cid = cell.get("id", "")
        delta = int(round(finals.get(cid, ax) - ax))
        if delta == 0:
            continue
        geo_elem = _geometry_child(cell)
        if geo_elem is None:
            continue
        try:
            rel_x = int(float(geo_elem.get("x", "0") or 0))
        except ValueError:
            rel_x = int(geo[0])
        geo_elem.set("x", str(rel_x + delta))
        changed = True
    return changed


def _grow_containers_once(
    root_element: ET.Element,
    warned: set[str] | None = None,
) -> bool:
    """Grow every container rect once so it encloses its descendants.

    Single deepest-first sweep of :func:`_contain_icons_in_containers`:
    each container grows to the UNION bounding box of all its
    descendants' absolute boxes (icon rects plus bottom-label boxes with
    the same geometry as :func:`_collect_obstacle_boxes`) plus
    ``_CONTAINER_PAD_PX`` on the right and bottom only. Cell models are
    re-read before EVERY container so an outer container sees the
    already-grown inner boxes written earlier in this same sweep. A
    descendant box left of / above the container origin (should not occur
    -- widening only moves icons RIGHT/DOWN) is warned about once (ids in
    ``warned`` are never warned twice) and left as-is; the union max()
    simply ignores left/top extents. Returns True when any container grew.
    """
    cells = {
        elem.get("id", ""): elem
        for elem in root_element.iter("mxCell")
        if elem.get("id", "")
    }
    if warned is None:
        warned = set()
    parent_of = {cid: (elem.get("parent") or "") for cid, elem in cells.items()}
    children: dict[str, list[str]] = {}
    for cid, parent_id in parent_of.items():
        if parent_id and parent_id in cells:
            children.setdefault(parent_id, []).append(cid)

    def _depth(cid: str) -> int:
        depth = 0
        seen = {cid}
        cur = parent_of.get(cid, "")
        while cur and cur not in ("0", "1") and cur not in seen:
            depth += 1
            seen.add(cur)
            cur = parent_of.get(cur, "")
        return depth

    def _descendants(cid: str) -> list[str]:
        out: list[str] = []
        stack = sorted(children.get(cid, []))
        while stack:
            cur = stack.pop()
            out.append(cur)
            stack.extend(sorted(children.get(cur, [])))
        return out

    # Structural rule needs child-vertex data from the ORIGINAL tree; a
    # growth step never moves icons, only container rects, so one snapshot
    # per sweep is sufficient and deterministic.
    children_by_id = _child_vertex_ids(root_element)
    container_ids = [
        cid
        for cid, elem in cells.items()
        if not _Cell(elem).is_edge
        and _is_container_cell(elem, children_by_id)
    ]
    # Deepest first (ties by id): outer containers see grown inner boxes.
    container_ids.sort(key=lambda cid: (-_depth(cid), cid))

    changed = False
    for cid in container_ids:
        elem = cells[cid]
        # Fresh model snapshot per container: inner containers grown
        # earlier in THIS sweep must feed the outer container's union.
        models = {cid2: _Cell(cells[cid2]) for cid2 in cells}
        origins = {cid2: m.abs_origin(models) for cid2, m in models.items()}
        model = models[cid]
        geo_elem = _geometry_child(elem)
        if geo_elem is None:
            continue
        abs_x, abs_y = origins[cid]
        union_right: float | None = None
        union_bottom: float | None = None
        escaped = False
        for did in _descendants(cid):
            dem = models.get(did)
            delem = cells.get(did)
            if dem is None or delem is None or dem.is_edge:
                continue
            if dem.w <= 0 or dem.h <= 0:
                continue
            dax, day = origins[did]
            boxes = [(dax, day, dax + dem.w, day + dem.h)]
            if _is_bottom_label_icon(delem):
                raw_style = delem.get("style", "")
                try:
                    lw = float(
                        style_dict(raw_style).get("labelWidth", "")
                        or _LABEL_WIDTH_PX
                    )
                except ValueError:
                    lw = _LABEL_WIDTH_PX
                lh = _estimate_label_reserve(delem)
                lx = dax + dem.w / 2.0 - lw / 2.0
                ly = day + dem.h + 4.0
                boxes.append((lx, ly, lx + lw, ly + lh))
            for bx0, by0, bx1, by1 in boxes:
                if union_right is None:
                    union_right, union_bottom = bx1, by1
                else:
                    union_right = max(union_right, bx1)
                    union_bottom = max(union_bottom, by1)
                if bx0 < abs_x or by0 < abs_y:
                    escaped = True
        if union_right is None:
            continue
        if escaped and cid not in warned:
            warned.add(cid)
            logger.warning(
                "diagram_render: container %s has a descendant box left of "
                "or above its origin -- that descendant is left as-is",
                cid,
            )
        new_w = max(model.w, (union_right - abs_x) + _CONTAINER_PAD_PX)
        new_h = max(model.h, (union_bottom - abs_y) + _CONTAINER_PAD_PX)
        if new_w > model.w + 1e-9 or new_h > model.h + 1e-9:
            geo_elem.set("width", _fmt(max(new_w, model.w)))
            geo_elem.set("height", _fmt(max(new_h, model.h)))
            changed = True
    return changed


def _nudge_label_border_straddlers_once(root_element: ET.Element) -> bool:
    """Nudge border-straddling bottom labels VERTICALLY clear, one round.

    Residual cleanup for :func:`_contain_icons_in_containers`: after the
    growth sweeps, a wide hanging label may still pierce a container
    outline's horizontal border line -- an icon whose label dips across a
    lower neighbour's TOP edge, or a grown right edge sliding under a
    floating icon's label. Growing cannot fix those (the crossing line is
    above/left of the container's own extent); the minimal vertical shift
    that puts the whole label clear of every threatened horizontal line
    wins. DOWNWARD shifts are preferred over upward ones (the whole
    pipeline only ever moves icons right/down); ties and fallbacks are
    ranked by magnitude. Candidates that still cross ANY border after the
    move are rejected; an unresolvable label is warned about and left
    as-is (never crashes). Returns True when any icon moved.
    """
    borders = container_border_rects(root_element)
    if not borders:
        return False
    crossed = [
        rec
        for rec in _bottom_label_records(root_element)
        if any(label_crosses_container_border(rec[4], rect[1:]) for rect in borders)
    ]
    if not crossed:
        return False

    deltas: dict[str, int] = {}
    for cell, _geo, _ax, _ay, label_box in crossed:
        cid = cell.get("id", "")
        lx, ly, lw, lh = label_box
        candidates: list[float] = []
        for _bid, bx, by, bw, bh in borders:
            if not (lx < bx + bw and bx < lx + lw):
                continue
            # Both horizontal outline lines (top AND bottom) can threaten
            # the label band: clear each by moving the whole label below
            # (down) or above (up) it.
            for line_y in (by, by + bh):
                if ly < line_y < ly + lh:
                    candidates.append(line_y + _BORDER_CLEARANCE_EPS_PX - ly)
                    candidates.append(line_y - _BORDER_CLEARANCE_EPS_PX - (ly + lh))
        if not candidates:
            # Only vertical-line crossings remain: those belong to the
            # horizontal nudge pass (_clear_container_border_labels).
            continue
        best: float | None = None
        for delta in sorted(set(candidates), key=lambda d: (d < 0, abs(d))):
            moved = (lx, ly + delta, lw, lh)
            if any(
                label_crosses_container_border(moved, rect[1:])
                for rect in borders
            ):
                continue
            best = delta
            break
        if best is None:
            logger.warning(
                "diagram_render: icon %s label straddles a container "
                "border with no clean vertical shift -- left as-is",
                cid,
            )
            continue
        deltas[cid] = int(round(best))

    changed = False
    for cell, geo, _ax, _ay, _label_box in crossed:
        delta = deltas.get(cell.get("id", ""), 0)
        if delta == 0:
            continue
        geo_elem = _geometry_child(cell)
        if geo_elem is None:
            continue
        try:
            rel_y = int(float(geo_elem.get("y", "0") or 0))
        except ValueError:
            rel_y = int(geo[1])
        geo_elem.set("y", str(rel_y + delta))
        changed = True
    return changed


def _contain_icons_in_containers(root_element: ET.Element) -> bool:
    """Grow container/group rects so their outlines never cross icons/labels.

    The horizontal-widening passes (:func:`_separate_overlapping_icons`
    and :func:`_clear_container_border_labels`) spread bottom-label icons
    along ABSOLUTE x-lanes across ALL parents, so an icon can be pushed
    out past its parent container's LLM-set fixed width -- the container
    border then crosses the icon square and its wide hanging label
    (audit kind ``"cborder"``). Growing a container's width/height does
    NOT move its descendants (they are positioned relative to the
    container origin and x/y stay untouched here), and the widening
    passes only ever move icons RIGHT and DOWN, so growing right/bottom
    always encloses them.

    Two alternating phases run to a fixed point (bounded at 4 rounds):

    1. :func:`_grow_containers_once` -- deepest-first sweep growing each
       container to the union of its descendants' absolute boxes plus
       ``_CONTAINER_PAD_PX`` on the right/bottom only, so an outer
       container sees already-grown inner boxes.
    2. :func:`_nudge_label_border_straddlers_once` -- residual cleanup
       for labels that still straddle a container's horizontal border
       line after growth (a label dipping across a lower neighbour's top
       edge, or a grown edge sliding under a floating label); these get
       the minimal validated VERTICAL shift (down preferred).

    Idempotent: a second invocation finds every container already
    enclosing and every label already clear, changes nothing, and the
    document stays byte-identical. Returns True when anything changed.
    """
    changed = False
    warned: set[str] = set()
    for _round in range(4):
        grew = _grow_containers_once(root_element, warned)
        nudged = _nudge_label_border_straddlers_once(root_element)
        # A vertical nudge can re-violate the column stacking the
        # separation pass established (a nudged-down icon crowding the
        # icon beneath it in the same lane): restore the stack INSIDE
        # this pass so the next normalize invocation stays byte-identical.
        restacked = _separate_overlapping_icons(root_element)
        changed = changed or grew or nudged or restacked
        if not (grew or nudged or restacked):
            break
    return changed


    return changed


def _repair_full_document(xml: str) -> str:
    """Geometry-lift an existing full mxfile/mxGraphModel document in place.

    Only touches attribute-form geometry; well-formed documents are returned
    byte-identical (no re-serialization).
    """
    try:
        parsed = ET.fromstring(xml)
    except ET.ParseError:
        return xml
    changed = False
    for cell in parsed.iter("mxCell"):
        if _lift_geometry_to_child(cell):
            changed = True
    if _normalize_bottom_label_styles(parsed):
        changed = True
    if _separate_overlapping_icons(parsed):
        changed = True
    # Icon positions are final after widening: grow container rects so no
    # outline ever crosses a pushed-out icon/label BEFORE the border-clear
    # and edge-routing passes see FINAL container geometry.
    if _contain_icons_in_containers(parsed):
        changed = True
    # Wide bottom labels of icons near/outside container edges pierce the
    # container OUTLINE: nudge them clear BEFORE positions go final.
    if _clear_container_border_labels(parsed):
        changed = True
    # The border-clear nudges can shift icons RIGHT again (lane cascade):
    # re-run containment so the FINAL container geometry handed to the
    # edge router still encloses every descendant.
    if _contain_icons_in_containers(parsed):
        changed = True
    # Positions and label widths are final here -- rewrite edges to
    # obstacle-clean routes BEFORE the byte-identity check so routing
    # counts as a change.
    if _route_edges_obstacle_aware(parsed):
        changed = True
    # Routes are final: place edge LABELS collision-free (hard rule:
    # label text never overlaps icons, labels, other labels or lines).
    if _place_edge_labels(parsed):
        changed = True
    if not changed:
        return xml
    # Rebuild preserving the original wrapper lines around <root>.
    head_match = re.search(r"<root[^>]*>", xml)
    tail_match = re.search(r"</root>", xml)
    if not head_match or not tail_match:
        return xml
    prefix = xml[: head_match.end()]
    suffix = xml[tail_match.start() :]
    lines = [prefix]
    for cell in parsed.iter("mxCell"):
        cell.text = None
        cell.tail = None
        lines.append(f"        {ET.tostring(cell, encoding='unicode')}\n")
    lines.append(suffix)
    return "".join(lines)


def normalize_drawio_document(xml: str) -> str:
    """Return a full mxfile document for the given (fragment or document) XML.

    Idempotent: a string that already contains ``<mxfile`` or
    ``<mxGraphModel`` is returned unchanged. Fragments get named styles
    expanded, sensible vertex/edge defaults, and the standard wrapper
    document built by hand so the formatting stays deterministic.
    """
    s = xml.strip()
    if not s:
        raise ValueError("empty diagram xml")

    if "<mxfile" in s or "<mxGraphModel" in s:
        # Pass-through is VALIDATED too: a malformed full document used to
        # slip into the artifact untouched; it now gets the same repair
        # chance and only degrades when repair cannot save it.
        try:
            ET.fromstring(s)
        except ET.ParseError as exc:
            candidate = _try_repair(s, exc)
            try:
                ET.fromstring(candidate)
            except ET.ParseError:
                raise ValueError(
                    f"unparseable diagram xml: {exc}"
                ) from exc
            return _repair_full_document(candidate)
        # Well-formed documents still get the geometry lift: LLM-emitted
        # cells often carry x/y/w/h as mxCell ATTRIBUTES, which draw.io's
        # codec ignores (degenerate bounds -> no stencil artwork, collapsed
        # layout). Byte-identical pass-through when nothing needs lifting.
        return _repair_full_document(s)

    try:
        parsed = ET.fromstring("<root>" + s + "</root>")
    except ET.ParseError as exc:
        candidate = _try_repair(s, exc)
        try:
            parsed = ET.fromstring("<root>" + candidate + "</root>")
        except ET.ParseError:
            raise ValueError(f"unparseable diagram xml: {exc}") from exc

    defs = collect_style_definitions(parsed)
    for cell in parsed.iter("mxCell"):
        cell.set("style", expand_style(cell.get("style", ""), defs))
        is_edge = cell.get("edge") == "1" or bool(
            cell.get("source") or cell.get("target")
        )
        if is_edge:
            cell.set("edge", "1")
            # Defensive: parentless edges render fine in today's draw.io,
            # but defaulting to the layer root insures against codec drift.
            if not cell.get("parent"):
                cell.set("parent", "1")
        else:
            # Shape default: top-level parent unless one was declared, and
            # HTML labels (draw.io's default rendering for shape values).
            cell.set("vertex", cell.get("vertex") or "1")
            if not cell.get("parent"):
                cell.set("parent", "1")
            if "html" not in cell.attrib:
                cell.set("html", "1")
            _lift_geometry_to_child(cell)

    # Wrap bottom-label text into fixed-width boxes BEFORE the separation
    # pass: its reserve estimator reads labelWidth from the style.
    _normalize_bottom_label_styles(parsed)

    # Separate bottom-labelled icons so their below-glyph labels never land
    # on the icon beneath (same fix the full-document path gets).
    _separate_overlapping_icons(parsed)

    # Icon positions are final after widening: grow container rects so no
    # outline ever crosses a pushed-out icon/label (return value unused --
    # fragments are always re-serialized below).
    _contain_icons_in_containers(parsed)

    # Container-border label clearance (same pass the full-document path
    # runs): border-piercing wide labels get nudged clear pre-routing.
    _clear_container_border_labels(parsed)

    # The border-clear nudges can shift icons RIGHT again (lane cascade):
    # re-run containment so the final container geometry still encloses
    # every descendant (return values unused -- fragments are re-serialized).
    _contain_icons_in_containers(parsed)

    # Positions/label widths final: rewrite edges to obstacle-clean routes
    # (hard rule: arrows never overlap icons or label text), then place
    # edge labels collision-free. Fragments are always re-serialized
    # below, so the return values are unused here.
    _route_edges_obstacle_aware(parsed)
    _place_edge_labels(parsed)

    iso_utc = datetime.now(UTC).isoformat(timespec="seconds")
    header = (
        f'<mxfile host="iacgenie" modified="{iso_utc}" agent="IaCGenie-T3"'
        ' version="24.7.8" type="device">\n'
        '  <diagram id="design" name="Page-1">\n'
        '    <mxGraphModel dx="1422" dy="798" grid="1" gridSize="10"'
        ' guides="1" tooltips="1" connect="1" arrows="1" fold="1" page="1"'
        ' pageScale="1" pageWidth="1600" pageHeight="1200" math="0"'
        ' shadow="0">\n'
        "      <root>\n"
        '        <mxCell id="0"/>\n'
        '        <mxCell id="1" parent="0"/>\n'
    )
    lines: list[str] = [header]
    for cell in parsed.iter("mxCell"):
        cell.text = None
        cell.tail = None
        lines.append(f"        {ET.tostring(cell, encoding='unicode')}\n")
    lines.append("      </root>\n    </mxGraphModel>\n  </diagram>\n</mxfile>")
    return "".join(lines)


def count_diagram_connections(document: str) -> tuple[int, int]:
    """Return ``(component_count, edge_count)`` of a normalized document.

    Components = non-edge mxCells excluding the implicit roots ("0"/"1")
    and containers (:func:`_is_container_cell`: style markers or structural
    containment -- the SAME classification the obstacle/audit passes use);
    edges = cells with ``edge="1"`` or both ``source`` and ``target``
    present. Raises ValueError on unparseable input (callers normalize
    first). Used by the Celery worker as an under-connection backstop for
    structurally valid but link-sparse diagrams.
    """
    try:
        parsed = ET.fromstring(document)
    except ET.ParseError as exc:
        raise ValueError(f"unparseable diagram xml: {exc}") from exc
    children_by_id = _child_vertex_ids(parsed)
    components = 0
    edges = 0
    for cell in parsed.iter("mxCell"):
        if cell.get("edge") == "1" or (cell.get("source") and cell.get("target")):
            edges += 1
            continue
        if cell.get("id") in ("0", "1"):
            continue
        if _is_container_cell(cell, children_by_id):
            continue
        components += 1
    return components, edges


# ---------------------------------------------------------------------------
# SVG preview rendering
# ---------------------------------------------------------------------------


def _fmt(value: float) -> str:
    """Compact numeric format: 180.0 -> '180', 12.5 -> '12.5'."""
    rounded = round(value, 1)
    if rounded == int(rounded):
        return str(int(rounded))
    return str(rounded)


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def style_dict(style_str: str) -> dict[str, str]:
    """Parse a drawio style string into k->v pairs (bare tokens ignored)."""
    out: dict[str, str] = {}
    for token in style_str.split(";"):
        if "=" in token:
            key, _, value = token.partition("=")
            out[key.strip()] = value.strip()
    return out


class _Cell:
    """Flat cell model used by the renderer."""

    def __init__(self, elem: ET.Element) -> None:
        self.id = elem.get("id", "")
        self.value = elem.get("value", "") or ""
        self.parent = elem.get("parent")
        self.source = elem.get("source")
        self.target = elem.get("target")
        self.style = style_dict(elem.get("style", ""))
        self.is_edge = elem.get("edge") == "1" or bool(self.source and self.target)
        # Geometry lives in an <mxGeometry as="geometry"> child after
        # normalization (attribute-form x/y/w/h is lifted into it); older
        # inputs may still carry the attributes directly. Child wins.
        geo = next(
            (
                c
                for c in elem
                if isinstance(c.tag, str)
                and c.tag.split("}")[-1] == "mxGeometry"
                and c.get("as") == "geometry"
            ),
            None,
        )
        gsrc = geo if geo is not None else elem
        self.x = _float_attr(gsrc, ("x",), 0.0)
        self.y = _float_attr(gsrc, ("y",), 0.0)
        self.w = _float_attr(gsrc, ("width", "w"), 0.0)
        self.h = _float_attr(gsrc, ("height", "h"), 0.0)

    def abs_origin(self, by_id: dict[str, _Cell]) -> tuple[float, float]:
        """Absolute origin: own offset + every parent container's offset.

        Child coordinates are relative to their parent container, so walk
        the parent chain upward. Stops at the implicit roots ("0"/"1") or a
        missing/unknown parent; a visited set guards cyclic data.
        """
        ax, ay = self.x, self.y
        seen = {self.id}
        parent_id = self.parent
        while parent_id and parent_id not in ("0", "1") and parent_id not in seen:
            parent = by_id.get(parent_id)
            if parent is None:
                break
            seen.add(parent_id)
            ax += parent.x
            ay += parent.y
            parent_id = parent.parent
        return ax, ay


def _float_attr(
    elem: ET.Element, names: tuple[str, ...], default: float
) -> float:
    for name in names:
        raw = elem.get(name)
        if raw is not None:
            try:
                return float(raw)
            except ValueError:
                return default
    return default


# ---------------------------------------------------------------------------
# Obstacle-aware edge routing + overlap audit
#
# Hard rule: every edge polyline anchors ON its source/target icon boundary
# and intersects ZERO other icon boxes and ZERO label boxes. The planner in
# services.diagram_routing is pure geometry; this section does the ET
# orchestration -- collect obstacle boxes (single source of truth shared by
# the router pass and the audit), plan a canonical route per edge, write
# boundary anchors + axis-aligned waypoints back onto the edge cells, and
# expose audit_edge_overlaps as the public proof of cleanliness.
# ---------------------------------------------------------------------------


class EdgeOverlap(NamedTuple):
    """One audited edge whose polyline or label text crosses an obstacle.

    ``overlaps`` holds sorted ``(id, kind)`` pairs: polyline hits carry
    the crossed box's owner id with kind ``"icon"`` or ``"label"``; label
    violations carry the offending box owner (``"icon"``/``"label"``),
    another edge's id with kind ``"elabel"`` (label-on-label) or
    ``"eline"`` (label within LINE_CLEARANCE of another edge's polyline),
    or a container id with kind ``"cborder"`` (a bottom-label icon's label
    box pierces one of that container's four outline border segments --
    reported as a standalone record with empty edge/source/target ids).
    An edge's own source/target ICON squares are exempt from the POLYLINE
    check and never reported; their LABEL boxes are NOT exempt (no line may
    cross ANY label text, matching the router's kind-aware exemption).
    """

    edge_id: str
    source_id: str
    target_id: str
    overlaps: tuple[tuple[str, str], ...]


def _collect_obstacle_boxes(root_element: ET.Element) -> list[ObstacleBox]:
    """Icon + bottom-label obstacle boxes in ABSOLUTE coordinates.

    Mirrors the reference auditor's box collection: every non-edge cell with
    positive geometry emits an ``"icon"`` box at its absolute origin (parent
    chain walk via :meth:`_Cell.abs_origin`), minus CONTAINERS classified by
    :func:`_is_container_cell` -- the SAME rule shared with
    :func:`count_diagram_connections` and :func:`container_border_rects`.
    A subnet/group box is therefore NEVER an icon obstacle: edges routing
    inside a subnet no longer trip phantom "crossing an icon" violations
    and the router stops avoiding them. Icons nested inside still get
    their own boxes (they are separate cells). Bottom-labelled AWS icons
    additionally emit a ``"label"`` box: label width centered on the icon,
    top edge 4px below the icon bottom, height from
    :func:`_estimate_label_reserve`.
    """
    children_by_id = _child_vertex_ids(root_element)
    cells = [_Cell(elem) for elem in root_element.iter("mxCell")]
    by_id = {cell.id: cell for cell in cells if cell.id}
    origins = {cell.id: cell.abs_origin(by_id) for cell in cells}
    boxes: list[ObstacleBox] = []
    for elem in root_element.iter("mxCell"):
        cell = by_id.get(elem.get("id", ""))
        if cell is None or cell.is_edge:
            continue
        if cell.w <= 0 or cell.h <= 0:
            continue
        raw_style = elem.get("style", "")
        if _is_container_cell(elem, children_by_id):
            continue
        ax, ay = origins[cell.id]
        boxes.append(ObstacleBox(ax, ay, cell.w, cell.h, cell.id, "icon"))
        if _is_bottom_label_icon(elem):
            style = style_dict(raw_style)
            try:
                lw = float(style.get("labelWidth", "") or _LABEL_WIDTH_PX)
            except ValueError:
                lw = _LABEL_WIDTH_PX
            lh = _estimate_label_reserve(elem)
            lx = ax + cell.w / 2.0 - lw / 2.0
            ly = ay + cell.h + 4.0
            boxes.append(ObstacleBox(lx, ly, lw, lh, cell.id, "label"))
    return boxes


def _apply_edge_route_style(style: str, route: Route) -> str:
    """Surgical style update: boundary anchors + orthogonal/rounded tokens.

    Replaces existing ``exitX/exitY/entryX/entryY`` tokens in place
    (last-wins, like :func:`expand_style`) and appends missing ones plus
    ``edgeStyle=orthogonalEdgeStyle`` / ``rounded=0``. All other tokens and
    their order pass through untouched. Idempotent: feeding the output back
    yields the identical string.
    """
    updates = {
        "exitX": _fmt(route.exit_x),
        "exitY": _fmt(route.exit_y),
        "entryX": _fmt(route.entry_x),
        "entryY": _fmt(route.entry_y),
        "edgeStyle": "orthogonalEdgeStyle",
        "rounded": "0",
    }
    result: list[str] = []
    seen: dict[str, int] = {}
    for token in style.split(";"):
        if not token.strip():
            continue
        if "=" in token:
            key = token.split("=", 1)[0].strip()
            if key in updates:
                if key in seen:
                    result[seen[key]] = f"{key}={updates[key]}"
                    continue
                seen[key] = len(result)
                result.append(f"{key}={updates[key]}")
                continue
        result.append(token)
    for key, value in updates.items():
        if key not in seen:
            result.append(f"{key}={value}")
    return ";".join(result)


def _set_edge_points(
    edge_cell: ET.Element, route: Route, parent_origin: tuple[float, float]
) -> bool:
    """Write the route's waypoints onto the edge's geometry child.

    Absolute waypoints are converted to the edge-parent coordinate space
    (``wp_abs - parent_origin``; identity for the usual ``parent="1"``).
    Any existing ``<Array as="points">`` is replaced. Returns True only
    when the structure actually changed, so a second pass is a no-op.
    """
    desired = [
        (round(wx - parent_origin[0]), round(wy - parent_origin[1]))
        for wx, wy in route.points
    ]
    geo = next(
        (
            c
            for c in edge_cell
            if isinstance(c.tag, str)
            and c.tag.split("}")[-1] == "mxGeometry"
            and c.get("as") == "geometry"
        ),
        None,
    )
    if geo is not None:
        arr = next(
            (
                c
                for c in geo
                if isinstance(c.tag, str)
                and c.tag.split("}")[-1] == "Array"
                and c.get("as") == "points"
            ),
            None,
        )
        current: list[tuple[float, float]] = []
        if arr is not None:
            for p in arr.findall("mxPoint"):
                current.append(
                    (
                        float(p.get("x", 0) or 0),
                        float(p.get("y", 0) or 0),
                    )
                )
        if (
            geo.get("relative") == "1"
            and current == [(float(x), float(y)) for x, y in desired]
        ):
            return False
        for c in list(geo):
            if (
                isinstance(c.tag, str)
                and c.tag.split("}")[-1] == "Array"
                and c.get("as") == "points"
            ):
                geo.remove(c)
    else:
        geo = ET.SubElement(edge_cell, "mxGeometry")
        geo.set("as", "geometry")
    geo.set("relative", "1")
    if desired:
        arr = ET.SubElement(geo, "Array")
        arr.set("as", "points")
        for x, y in desired:
            point = ET.SubElement(arr, "mxPoint")
            point.set("x", str(x))
            point.set("y", str(y))
    return True


def _route_edges_obstacle_aware(root_element: ET.Element) -> bool:
    """Rewrite every routable edge to a canonical obstacle-clean route.

    Runs AFTER positions and label widths are final (post separation pass).
    Obstacles and corridors are computed once per document; edges without
    resolvable source/target geometry (free-floating arrows) and self-loops
    are skipped untouched. Pathological edges keep a best-effort route
    (logged once per edge) -- an edge is never dropped. Returns True when
    any style or waypoint was written.
    """
    boxes = _collect_obstacle_boxes(root_element)
    cells = [_Cell(elem) for elem in root_element.iter("mxCell")]
    by_id = {cell.id: cell for cell in cells if cell.id}
    origins = {cell.id: cell.abs_origin(by_id) for cell in cells}

    changed = False
    for elem in root_element.iter("mxCell"):
        if elem.get("edge") != "1" and not (
            elem.get("source") and elem.get("target")
        ):
            continue
        sid = elem.get("source")
        tid = elem.get("target")
        if not sid or not tid or sid == tid:
            continue
        src = by_id.get(sid)
        dst = by_id.get(tid)
        if src is None or dst is None or src.is_edge or dst.is_edge:
            continue
        if src.w <= 0 or src.h <= 0 or dst.w <= 0 or dst.h <= 0:
            continue
        sx, sy = origins[sid]
        tx, ty = origins[tid]
        route = plan_route(
            Rect(sx, sy, src.w, src.h),
            Rect(tx, ty, dst.w, dst.h),
            sid,
            tid,
            boxes,
            tol=0.0,
            margin=ROUTER_MARGIN_PX,
            clearance=CHANNEL_CLEARANCE_PX,
            max_corridors=MAX_CORRIDOR_CANDIDATES,
        )
        old_style = elem.get("style", "")
        new_style = _apply_edge_route_style(old_style, route)
        if new_style != old_style:
            elem.set("style", new_style)
            changed = True
        # Waypoints live in the edge's parent coordinate space; real edges
        # use parent="1" (identity), but container-parented edges resolve.
        parent_origin = (0.0, 0.0)
        parent_id = elem.get("parent")
        if parent_id and parent_id not in ("0", "1") and parent_id in by_id:
            parent_origin = by_id[parent_id].abs_origin(by_id)
        if _set_edge_points(elem, route, parent_origin):
            changed = True
        if not route.clean:
            logger.warning(
                "diagram_render: edge %s (%s->%s) routed best-effort, "
                "%d overlap(s)",
                elem.get("id", ""),
                sid,
                tid,
                route.hits,
            )
    return changed


# Label-placement geometry constants: ONE source of truth shared by the
# placement pass (:func:`_place_edge_labels`) and the audit
# (:func:`audit_edge_overlaps`), so placement-clean implies audit-clean.
# The label box is inflated by ELABEL_PAD_* before intersection tests
# (conservative text-metric slack); LINE_CLEARANCE_PX is the minimum
# gap between a label box and any OTHER edge's polyline.
ELABEL_PAD_X = 8.0
ELABEL_PAD_Y = 6.0
LINE_CLEARANCE_PX = 6.0


def _geometry_child(cell: ET.Element) -> ET.Element | None:
    """The ``<mxGeometry as="geometry">`` child of a cell, if present."""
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


def _edge_label_offset(cell: ET.Element) -> tuple[float, float]:
    """Read the ``<mxPoint as="offset">`` label shift written by placement.

    draw.io shifts the rendered edge label from its default path midpoint
    by this integer offset; absent/malformed children mean (0, 0).
    """
    geo = _geometry_child(cell)
    if geo is None:
        return (0.0, 0.0)
    for c in geo:
        if (
            isinstance(c.tag, str)
            and c.tag.split("}")[-1] == "mxPoint"
            and c.get("as") == "offset"
        ):
            try:
                return (
                    float(c.get("x", 0) or 0),
                    float(c.get("y", 0) or 0),
                )
            except ValueError:
                return (0.0, 0.0)
    return (0.0, 0.0)


def _edge_route_points(
    elem: ET.Element,
    by_id: dict[str, "_Cell"],
    origins: dict[str, tuple[float, float]],
) -> list[tuple[float, float]] | None:
    """Simulate the absolute polyline draw.io renders for an edge cell.

    Boundary anchors from ``exitX/exitY/entryX/entryY`` fractions of the
    source/target geometry, then the stored ``<Array as="points">``
    waypoints resolved through the edge's PARENT abs-origin, then H-then-V
    orthogonalization (a no-op for fully axis-aligned polylines). Returns
    None when the endpoints (or their geometry) are unresolvable -- the
    single shared route simulation behind both the router-adjacent label
    placement and :func:`audit_edge_overlaps`.
    """
    sid = elem.get("source")
    tid = elem.get("target")
    if not sid or not tid or sid not in by_id or tid not in by_id:
        return None
    src = by_id[sid]
    dst = by_id[tid]
    if src.w <= 0 or src.h <= 0 or dst.w <= 0 or dst.h <= 0:
        return None
    style = style_dict(elem.get("style", ""))
    sx, sy = origins[sid]
    tx, ty = origins[tid]
    pts: list[tuple[float, float]] = [
        (sx + _audit_float(style, "exitX") * src.w,
         sy + _audit_float(style, "exitY") * src.h)
    ]
    parent_origin = (0.0, 0.0)
    parent_id = elem.get("parent")
    if parent_id and parent_id not in ("0", "1") and parent_id in by_id:
        parent_origin = by_id[parent_id].abs_origin(by_id)
    geo = _geometry_child(elem)
    arr = (
        next(
            (
                c
                for c in geo
                if isinstance(c.tag, str)
                and c.tag.split("}")[-1] == "Array"
                and c.get("as") == "points"
            ),
            None,
        )
        if geo is not None
        else None
    )
    if arr is not None:
        for p in arr.findall("mxPoint"):
            try:
                wx = float(p.get("x", 0) or 0) + parent_origin[0]
                wy = float(p.get("y", 0) or 0) + parent_origin[1]
            except ValueError:
                continue
            pts.append((wx, wy))
    pts.append(
        (tx + _audit_float(style, "entryX") * dst.w,
         ty + _audit_float(style, "entryY") * dst.h)
    )
    ortho = [pts[0]]
    for a, b in zip(pts, pts[1:]):
        if abs(a[0] - b[0]) > 1e-6 and abs(a[1] - b[1]) > 1e-6:
            ortho.append((b[0], a[1]))
        ortho.append(b)
    return ortho


def _polyline_midpoint(
    points: Sequence[tuple[float, float]]
) -> tuple[float, float]:
    """The point at HALF the total polyline length (draw.io's label spot).

    Walks the segments accumulating length; degenerate (zero-length)
    polylines yield the first point.
    """
    seglens: list[float] = []
    total = 0.0
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        seg = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        seglens.append(seg)
        total += seg
    if total <= 0.0 or not points:
        return points[0]
    target = total / 2.0
    walked = 0.0
    for (x1, y1), (x2, y2), seg in zip(points, points[1:], seglens):
        if walked + seg >= target:
            frac = 0.0 if seg <= 0.0 else (target - walked) / seg
            return (x1 + (x2 - x1) * frac, y1 + (y2 - y1) * frac)
        walked += seg
    return points[-1]


def _edge_label_box(
    cell: ET.Element, route_points: Sequence[tuple[float, float]]
) -> tuple[float, float, float, float]:
    """Estimated rendered edge-label footprint ``(cx, cy, w, h)``.

    Conservative text metrics shared by placement AND audit (single source
    of truth): HTML tags stripped, ``<br>`` split into lines, width from
    the LONGEST line at ``fontSize * 0.62`` per char plus 12px padding,
    height ``fontSize * 1.5`` (fontSize from the edge style, default 10).
    ``(cx, cy)`` is the DEFAULT draw.io position: the path midpoint at
    half the total polyline length along :func:`_polyline_midpoint`.
    """
    style = style_dict(cell.get("style", ""))
    try:
        font_size = float(style.get("fontSize", "10"))
    except ValueError:
        font_size = 10.0
    text = _sanitize_label(cell.get("value", "") or "")
    max_line = max((len(line) for line in text.split("\n")), default=0)
    w = max_line * font_size * 0.62 + 12.0
    h = font_size * 1.5
    cx, cy = _polyline_midpoint(route_points)
    return (cx, cy, w, h)


def _rect_intersects(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> bool:
    """True when two (x, y, w, h) rectangles overlap (touching = clear)."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def _label_padded_box(
    cx: float, cy: float, w: float, h: float
) -> tuple[float, float, float, float]:
    """Label footprint inflated by the conservative placement paddings."""
    return (
        cx - w / 2.0 - ELABEL_PAD_X,
        cy - h / 2.0 - ELABEL_PAD_Y,
        w + 2.0 * ELABEL_PAD_X,
        h + 2.0 * ELABEL_PAD_Y,
    )


def _label_position_clear(
    cx: float,
    cy: float,
    w: float,
    h: float,
    boxes: Sequence[ObstacleBox],
    placed_boxes: Sequence[tuple[float, float, float, float]],
    other_polylines: Sequence[tuple[str, Sequence[tuple[float, float]]]],
    own_edge_id: str,
) -> bool:
    """Is a label centered at ``(cx, cy)`` collision-free?

    The pad-inflated label box must intersect NO icon box, NO icon label
    box, NO already-placed edge label box, and stay at least
    ``LINE_CLEARANCE_PX`` clear of every OTHER edge's polyline (the label
    rides its OWN edge, which is exempt). Identical semantics to the
    label branch of :func:`audit_edge_overlaps`.
    """
    padded = _label_padded_box(cx, cy, w, h)
    for box in boxes:
        if _rect_intersects(padded, (box.x, box.y, box.w, box.h)):
            return False
    for placed in placed_boxes:
        if _rect_intersects(padded, placed):
            return False
    label_obstacle = ObstacleBox(padded[0], padded[1], padded[2], padded[3], "", "")
    for edge_id, pts in other_polylines:
        if edge_id == own_edge_id:
            continue
        for i in range(len(pts) - 1):
            if segment_hits_box(pts[i], pts[i + 1], label_obstacle, LINE_CLEARANCE_PX):
                return False
    return True


def _label_exterior_channel_candidates(
    route_points: Sequence[tuple[float, float]],
    w: float,
    h: float,
    boxes: Sequence[ObstacleBox],
) -> list[tuple[float, float]]:
    """Exterior-channel candidates ABOVE the topmost and BELOW the bottom box.

    Layouts reserve wide empty bands above the top obstacle row and below
    the bottom label row; every horizontal run of the route contributes a
    candidate at its x-midpoint in each band (above first, then below).
    The vertical clearance mirrors the placement pad chain plus a 4px
    safety slack so the padded label box cannot touch any obstacle box.
    Pure geometry over the obstacle boxes -- deterministic and bounded by
    the number of horizontal runs.
    """
    if not boxes:
        return []
    min_box_y = min(box.y for box in boxes)
    label_bottoms = [
        box.y + box.h for box in boxes if box.kind == "label"
    ] or [box.y + box.h for box in boxes]
    max_label_bottom = max(label_bottoms)
    margin = h / 2.0 + ELABEL_PAD_Y + LINE_CLEARANCE_PX + 4.0
    centers: list[tuple[float, float]] = []
    for (x1, y1), (x2, y2) in zip(route_points, route_points[1:]):
        if abs(y1 - y2) >= 1e-6:  # vertical run -> no exterior channel
            continue
        mid_x = (x1 + x2) / 2.0
        centers.append((mid_x, min_box_y - margin))
        centers.append((mid_x, max_label_bottom + margin))
    return centers


def _label_band_gap_candidates(
    route_points: Sequence[tuple[float, float]],
    w: float,
    h: float,
    boxes: Sequence[ObstacleBox],
) -> list[tuple[float, float]]:
    """Free-band candidates between adjacent icon-label boxes of one row.

    Label boxes sharing a y-band are sorted by x; each horizontal gap wide
    enough for the padded label yields ONE candidate at the gap's x-center
    and the band's vertical center -- but only when the edge route actually
    passes near that x-range (route bounding box expanded by the label's
    padded half-width). Bands run top-to-bottom, gaps left-to-right:
    deterministic and bounded by the label-box count.
    """
    label_boxes = [box for box in boxes if box.kind == "label"]
    if len(label_boxes) < 2:
        return []
    bands: list[list[ObstacleBox]] = []
    for box in sorted(label_boxes, key=lambda b: (b.y, b.x)):
        for band in bands:
            head = band[0]
            if abs(head.y - box.y) < 1e-6 and abs(head.h - box.h) < 1e-6:
                band.append(box)
                break
        else:
            bands.append([box])
    xs = [p[0] for p in route_points]
    reach = w / 2.0 + ELABEL_PAD_X + LINE_CLEARANCE_PX
    centers: list[tuple[float, float]] = []
    for band in bands:
        band.sort(key=lambda b: b.x)
        band_cy = band[0].y + band[0].h / 2.0
        for left, right in zip(band, band[1:]):
            gap_left = left.x + left.w
            gap_right = right.x
            if gap_right - gap_left < w + 2.0 * ELABEL_PAD_X:
                continue  # too narrow for this label ever to fit cleanly
            gap_mid = (gap_left + gap_right) / 2.0
            if min(xs) > gap_mid + reach or max(xs) < gap_mid - reach:
                continue  # route does not pass near this band gap
            centers.append((gap_mid, band_cy))
    return centers


def _label_candidate_centers(
    route_points: Sequence[tuple[float, float]],
    w: float,
    h: float,
    boxes: Sequence[ObstacleBox] = (),
) -> list[tuple[float, float]]:
    """Ordered candidate label centers along the edge route.

    Spec order: (1) the midpoint of the LONGEST segment, (2) the
    midpoints of the remaining segments ordered by proximity to the path
    midpoint, (3) the path midpoint itself. Because a coincident route
    (two parallel edges routed onto the SAME polyline) puts every on-path
    candidate within ``LINE_CLEARANCE_PX`` of the other edge's line, a
    deterministic lateral fallback -- each segment midpoint shifted
    perpendicular by the padded half-height plus the line clearance --
    is appended after the on-path candidates. Two further bounded,
    deterministic fallback families are appended AFTER the lateral rings
    and BEFORE suppression: exterior-channel centers above the topmost /
    below the bottommost obstacle boxes (:func:`_label_exterior_channel_candidates`)
    and free-band centers between adjacent icon-label boxes when the route
    passes near the gap (:func:`_label_band_gap_candidates`). The obstacle
    boxes feed those two families; an empty ``boxes`` degrades to the
    historical candidate set. Duplicates collapse.
    """
    segments = list(zip(route_points, route_points[1:]))
    segmids: list[tuple[float, float]] = []
    lengths: list[float] = []
    for (x1, y1), (x2, y2) in segments:
        segmids.append(((x1 + x2) / 2.0, (y1 + y2) / 2.0))
        lengths.append(((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5)
    path_mid = _polyline_midpoint(route_points)
    # (1) longest segment first; (2) the rest by proximity to path midpoint.
    longest = max(range(len(lengths)), key=lambda i: (lengths[i], -i))
    rest = sorted(
        (i for i in range(len(lengths)) if i != longest),
        key=lambda i: (
            (segmids[i][0] - path_mid[0]) ** 2 + (segmids[i][1] - path_mid[1]) ** 2,
            i,
        ),
    )
    ordered = [longest, *rest]
    centers = [segmids[i] for i in ordered]
    # Lateral fallback for coincident parallel routes (see docstring):
    # progressively farther perpendicular rings, nearest first.
    base_shift = h / 2.0 + ELABEL_PAD_Y + LINE_CLEARANCE_PX + 2.0
    for i in ordered:
        (x1, y1), (x2, y2) = segments[i]
        mx, my = segmids[i]
        if abs(y1 - y2) < 1e-6:  # horizontal run -> shift above, then below
            signs = ((0.0, -1.0), (0.0, 1.0))
        else:  # vertical run -> shift left, then right
            signs = ((-1.0, 0.0), (1.0, 0.0))
        for ring in (1, 2, 3, 4):
            shift = base_shift * ring
            centers.extend((mx + nx * shift, my + ny * shift) for nx, ny in signs)
    # Open-region fallbacks (exterior channels, then label-band gaps):
    # tried AFTER all on-path + lateral candidates, BEFORE suppression.
    centers.extend(_label_exterior_channel_candidates(route_points, w, h, boxes))
    centers.extend(_label_band_gap_candidates(route_points, w, h, boxes))
    deduped: list[tuple[float, float]] = []
    seen: set[tuple[int, int]] = set()
    for cx, cy in centers:
        key = (round(cx, 3), round(cy, 3))
        if key not in seen:
            seen.add(key)
            deduped.append((cx, cy))
    return deduped


def _place_edge_labels(root_element: ET.Element) -> bool:
    """Position every edge LABEL collision-free (hard rule: zero overlaps).

    Runs AFTER :func:`_route_edges_obstacle_aware` (routes are final here)
    in both normalize paths. Edges are processed in DOCUMENT ORDER; for
    each label-bearing edge the candidate centers from
    :func:`_label_candidate_centers` are tested with
    :func:`_label_position_clear` (single estimator
    :func:`_edge_label_box`, shared with the audit). The first clean
    candidate is written as draw.io's standard label-offset mechanism:
    an integer ``<mxPoint as="offset">`` child of the edge's mxGeometry
    shifting the label from its default path midpoint (any pre-existing
    offset child is replaced -- idempotent). When NO candidate is clean
    the value is stripped as the last-resort fallback (logged, never
    crashing, never leaving an overlapping label). Returns True when any
    offset was written/removed or a value suppressed.
    """
    boxes = _collect_obstacle_boxes(root_element)
    cells = [_Cell(elem) for elem in root_element.iter("mxCell")]
    by_id = {cell.id: cell for cell in cells if cell.id}
    origins = {cell.id: cell.abs_origin(by_id) for cell in cells}

    edge_routes: list[tuple[ET.Element, list[tuple[float, float]]]] = []
    for elem in root_element.iter("mxCell"):
        if elem.get("edge") != "1" and not (
            elem.get("source") and elem.get("target")
        ):
            continue
        pts = _edge_route_points(elem, by_id, origins)
        if pts is None:
            continue
        edge_routes.append((elem, pts))
    other_polylines = [
        (elem.get("id", ""), pts) for elem, pts in edge_routes
    ]

    placed_boxes: list[tuple[float, float, float, float]] = []
    changed = False
    for elem, pts in edge_routes:
        value = elem.get("value", "") or ""
        if not value.strip():
            continue
        edge_id = elem.get("id", "")
        cx0, cy0, w, h = _edge_label_box(elem, pts)
        chosen: tuple[int, int] | None = None
        for cx, cy in _label_candidate_centers(pts, w, h, boxes):
            # Snap to the integer offset draw.io will actually apply so
            # the cleanness test matches the audit byte-for-byte.
            dx = round(cx - cx0)
            dy = round(cy - cy0)
            if _label_position_clear(
                cx0 + dx, cy0 + dy, w, h, boxes, placed_boxes,
                other_polylines, edge_id,
            ):
                chosen = (dx, dy)
                break
        if chosen is None:
            elem.set("value", "")
            logger.warning(
                "diagram_render: edge %s label suppressed — no clean position",
                edge_id,
            )
            changed = True
            continue
        if _edge_label_offset(elem) == (float(chosen[0]), float(chosen[1])):
            # Already at the winning position -- leave the bytes untouched.
            placed_boxes.append(
                (cx0 + chosen[0] - w / 2.0, cy0 + chosen[1] - h / 2.0, w, h)
            )
            continue
        geo = _geometry_child(elem)
        if geo is None:
            geo = ET.SubElement(elem, "mxGeometry")
            geo.set("as", "geometry")
        for c in list(geo):
            if (
                isinstance(c.tag, str)
                and c.tag.split("}")[-1] == "mxPoint"
                and c.get("as") == "offset"
            ):
                geo.remove(c)
        if chosen != (0, 0):
            offset = ET.SubElement(geo, "mxPoint")
            offset.set("as", "offset")
            offset.set("x", str(chosen[0]))
            offset.set("y", str(chosen[1]))
        changed = True
        placed_boxes.append(
            (cx0 + chosen[0] - w / 2.0, cy0 + chosen[1] - h / 2.0, w, h)
        )
    return changed



def _audit_float(style: dict[str, str], key: str) -> float:
    """Parse an anchor-fraction style token, defaulting to center (0.5)."""
    try:
        return float(style.get(key, "0.5"))
    except ValueError:
        return 0.5


def audit_edge_overlaps(
    document: str | ET.Element, tolerance_px: float = 0.5
) -> list[EdgeOverlap]:
    """Audit a diagram for edge polylines AND edge labels crossing obstacles.

    Accepts a full mxfile/mxGraphModel document string (or an already
    parsed root element). Simulates each edge's route exactly the way draw.io
    renders it (:func:`_edge_route_points`): boundary anchors from
    ``exitX/exitY/entryX/entryY`` fractions of the source/target geometry,
    the stored ``<Array as="points">`` waypoints resolved through the edge's
    PARENT abs-origin, then H-then-V orthogonalization. Every segment is
    tested against every obstacle box (see :func:`_collect_obstacle_boxes`)
    inflated by ``tolerance_px``; the edge's own source/target boxes and
    labels are exempt.

    Label branch (hard rule: NO label overlaps anything): for each edge
    with a value, the label footprint is estimated with the SAME estimator
    the placement pass uses (:func:`_edge_label_box`, default path midpoint)
    plus any ``<mxPoint as="offset">`` child shift. Violations are reported
    when the pad-inflated label box intersects any icon box / icon label
    box (kinds ``"icon"``/``"label"``) or another edge's label box (kind
    ``"elabel"``), or comes within ``LINE_CLEARANCE_PX`` of another edge's
    polyline (kind ``"eline"``, own edge exempt). Placement-clean implies
    audit-clean: identical estimator, paddings and clearance.

    Edges with unresolvable endpoints are skipped. Raises ValueError on
    unparseable string input, like :func:`count_diagram_connections`.
    """
    if isinstance(document, str):
        try:
            parsed = ET.fromstring(document)
        except ET.ParseError as exc:
            raise ValueError(f"unparseable diagram xml: {exc}") from exc
    else:
        parsed = document

    boxes = _collect_obstacle_boxes(parsed)
    cells = [_Cell(elem) for elem in parsed.iter("mxCell")]
    by_id = {cell.id: cell for cell in cells if cell.id}
    origins = {cell.id: cell.abs_origin(by_id) for cell in cells}

    # Resolved routes once; polylines double as clearance references for
    # the label branch, so every edge is simulated exactly once.
    edge_infos: list[
        tuple[ET.Element, str, str, list[tuple[float, float]]]
    ] = []
    for elem in parsed.iter("mxCell"):
        if elem.get("edge") != "1" and not (
            elem.get("source") and elem.get("target")
        ):
            continue
        pts = _edge_route_points(elem, by_id, origins)
        if pts is None:
            continue
        edge_infos.append(
            (elem, elem.get("source", ""), elem.get("target", ""), pts)
        )

    # Label footprints parallel to edge_infos (None for valueless edges).
    label_rects: list[tuple[tuple[float, float, float, float],
                             tuple[float, float, float, float]] | None] = []
    for elem, _sid, _tid, pts in edge_infos:
        value = elem.get("value", "") or ""
        if not value.strip():
            label_rects.append(None)
            continue
        cx, cy, w, h = _edge_label_box(elem, pts)
        ox, oy = _edge_label_offset(elem)
        raw = (cx + ox - w / 2.0, cy + oy - h / 2.0, w, h)
        label_rects.append((raw, _label_padded_box(cx + ox, cy + oy, w, h)))

    overlaps: list[EdgeOverlap] = []
    for idx, (elem, sid, tid, ortho) in enumerate(edge_infos):
        hits: set[tuple[str, str]] = set()
        for box in boxes:
            # Kind-aware exemption mirroring services.diagram_routing.
            # polyline_hit_count: ONLY the endpoints' own ICON squares are
            # exempt; label boxes are NEVER exempt -- a line must not run
            # over ANY label text, including an endpoint's own hanging
            # label (router-clean => audit-clean stays an implication).
            if box.kind == "icon" and box.owner_id in (sid, tid):
                continue
            for i in range(len(ortho) - 1):
                if segment_hits_box(ortho[i], ortho[i + 1], box, tolerance_px):
                    hits.add((box.owner_id, box.kind))
                    break
        label = label_rects[idx]
        if label is not None:
            _raw, padded = label
            label_obstacle = ObstacleBox(
                padded[0], padded[1], padded[2], padded[3], "", ""
            )
            for box in boxes:
                if _rect_intersects(padded, (box.x, box.y, box.w, box.h)):
                    hits.add((box.owner_id, box.kind))
            for jdx, (other_elem, _osid, _otid, oortho) in enumerate(edge_infos):
                if jdx == idx:
                    continue
                other_id = other_elem.get("id", "")
                other_label = label_rects[jdx]
                if other_label is not None and _rect_intersects(
                    padded, other_label[0]
                ):
                    hits.add((other_id, "elabel"))
                for i in range(len(oortho) - 1):
                    if segment_hits_box(
                        oortho[i], oortho[i + 1], label_obstacle, LINE_CLEARANCE_PX
                    ):
                        hits.add((other_id, "eline"))
                        break
        if hits:
            overlaps.append(
                EdgeOverlap(elem.get("id", ""), sid, tid, tuple(sorted(hits)))
            )

    # Container-border-vs-label-box checks (kind "cborder"): a bottom-label
    # icon's label box must not pierce any container outline segment. The
    # border geometry is the SAME helper pair the _clear_container_border_labels
    # pass uses, so pass-clean implies audit-clean here too. Reported as
    # standalone records (empty edge/source/target ids), deterministic order.
    borders = container_border_rects(parsed)
    if borders:
        for box in boxes:
            if box.kind != "label":
                continue
            for cid, bx, by, bw, bh in borders:
                if label_crosses_container_border(
                    (box.x, box.y, box.w, box.h), (bx, by, bw, bh)
                ):
                    overlaps.append(EdgeOverlap("", "", "", ((cid, "cborder"),)))
                    break
    return overlaps


def _sanitize_label(value: str) -> str:
    """Turn an mxCell value into plain multi-line text."""
    text = value.replace("<br>", "\n").replace("<br/>", "\n")
    text = _TAG_RE.sub("", text)
    return html.unescape(text)


_PLACEHOLDER_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="240" height="120"'
    b' viewBox="0 0 240 120"><rect width="240" height="120" fill="#ffffff"/>'
    b'<text x="120" y="64" text-anchor="middle" font-size="13"'
    b' fill="#666666">empty diagram</text></svg>'
)

_MARKER_DEFS = (
    '<defs><marker id="t3arrow" viewBox="0 0 10 10" refX="9" refY="5"'
    ' markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
    '<path d="M0,0 L10,5 L0,10 z" fill="#000000"/></marker></defs>'
)


def render_svg(drawio_xml: str) -> bytes:
    """Render a pragmatic preview SVG for a drawio document/fragment.

    Normalizes first (idempotent for full documents), then draws vertices
    as rects with centered/aligned labels and edges as clipped center-to-
    center lines with arrow markers. Deterministic output: no timestamps,
    no randomness.
    """
    document = normalize_drawio_document(drawio_xml)
    try:
        tree = ET.fromstring(document)
    except ET.ParseError as exc:
        raise ValueError(f"unparseable diagram xml: {exc}") from exc

    cells = [_Cell(elem) for elem in tree.iter("mxCell")]
    by_id = {cell.id: cell for cell in cells if cell.id}
    origins = {cell.id: cell.abs_origin(by_id) for cell in cells}

    vertices = [c for c in cells if not c.is_edge and c.w > 0 and c.h > 0]
    edges = [c for c in cells if c.is_edge and c.source and c.target]

    if not vertices and not edges:
        return _PLACEHOLDER_SVG

    parts: list[str] = []

    # Vertices in document order (containers precede children in the model
    # output, so this paints correctly).
    for cell in vertices:
        style = cell.style
        ax, ay = origins[cell.id]
        fill = style.get("fillColor", "#FFFFFF")
        stroke = style.get("strokeColor", "#000000")
        stroke_width = style.get("strokeWidth", "1")
        rect_attrs = [
            f'x="{_fmt(ax)}"',
            f'y="{_fmt(ay)}"',
            f'width="{_fmt(cell.w)}"',
            f'height="{_fmt(cell.h)}"',
            f'fill="{fill}"',
            f'stroke="{stroke}"',
            f'stroke-width="{stroke_width}"',
        ]
        if style.get("rounded") == "1":
            rect_attrs.append('rx="8"')
        if style.get("dashed") == "1":
            rect_attrs.append('stroke-dasharray="6 4"')
        parts.append("<rect " + " ".join(rect_attrs) + "/>")

        label = _sanitize_label(cell.value)
        if not label:
            continue
        font_size = float(style.get("fontSize", "12"))
        font_color = style.get("fontColor", "#000000")
        anchor = "middle"
        tx = ax + cell.w / 2.0
        ty = ay + cell.h / 2.0 + font_size * 0.35
        if style.get("align") == "left":
            anchor, tx = "start", ax + 6
        elif style.get("align") == "right":
            anchor, tx = "end", ax + cell.w - 6
        v_align = style.get("verticalAlign")
        if v_align == "top":
            ty = ay + font_size + 4
        elif v_align == "bottom":
            ty = ay + cell.h - 4
        if style.get("verticalLabelPosition") == "bottom":
            # Label sits below the icon rather than inside it.
            anchor = "middle"
            tx = ax + cell.w / 2.0
            ty = ay + cell.h + font_size + 4

        lines = label.split("\n")
        tspans = ""
        for i, line in enumerate(lines):
            pos = (
                f'x="{_fmt(tx)}" y="{_fmt(ty)}"'
                if i == 0
                else f'x="{_fmt(tx)}" dy="1.2em"'
            )
            tspans += f"<tspan {pos}>{_xml_escape(line)}</tspan>"
        parts.append(
            f'<text text-anchor="{anchor}" font-size="{_fmt(font_size)}"'
            f' fill="{font_color}">{tspans}</text>'
        )

    # Edge endpoints (absolute centers), clipped at each rect border.
    edge_points: list[tuple[float, float]] = []
    edge_segments: list[
        tuple[tuple[float, float], tuple[float, float], str, bool, str]
    ] = []
    for cell in edges:
        src = by_id.get(cell.source)
        dst = by_id.get(cell.target)
        if src is None or dst is None:
            continue
        sx, sy = origins[src.id]
        dx_, dy_ = origins[dst.id]
        a = (sx + src.w / 2.0, sy + src.h / 2.0)
        b = (dx_ + dst.w / 2.0, dy_ + dst.h / 2.0)
        a_clip = _clip_t(a, b, src, origins[src.id])
        b_clip = _clip_t(b, a, dst, origins[dst.id])
        ap = (a[0] + a_clip * (b[0] - a[0]), a[1] + a_clip * (b[1] - a[1]))
        bp = (b[0] + b_clip * (a[0] - b[0]), b[1] + b_clip * (a[1] - b[1]))
        stroke = cell.style.get("strokeColor", "#000000")
        dashed = cell.style.get("dashed") == "1"
        edge_segments.append((ap, bp, stroke, dashed, cell.value))
        edge_points.extend([ap, bp])

    for ap, bp, stroke, dashed, raw_label in edge_segments:
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        parts.append(
            f'<line x1="{_fmt(ap[0])}" y1="{_fmt(ap[1])}"'
            f' x2="{_fmt(bp[0])}" y2="{_fmt(bp[1])}" stroke="{stroke}"'
            f' stroke-width="1.5" marker-end="url(#t3arrow)"{dash}/>'
        )
        # Edge labels ride on top of the line with a white halo.
        label = _sanitize_label(raw_label)
        if label:
            mid = ((ap[0] + bp[0]) / 2.0, (ap[1] + bp[1]) / 2.0)
            parts.append(
                f'<text x="{_fmt(mid[0])}" y="{_fmt(mid[1])}"'
                f' font-size="10" fill="#000000" paint-order="stroke"'
                f' stroke="#FFFFFF" stroke-width="3" text-anchor="middle">'
                f"{_xml_escape(label)}</text>"
            )

    # Canvas bbox: union of vertex rects and edge endpoints, padded 40/side.
    min_x = min(origins[c.id][0] for c in vertices)
    min_y = min(origins[c.id][1] for c in vertices)
    max_x = max(origins[c.id][0] + c.w for c in vertices)
    max_y = max(origins[c.id][1] + c.h for c in vertices)
    for px, py in edge_points:
        min_x, min_y = min(min_x, px), min(min_y, py)
        max_x, max_y = max(max_x, px), max(max_y, py)
    min_x -= 40
    min_y -= 40
    max_x += 40
    max_y += 40
    width = int(max_x - min_x)
    height = int(max_y - min_y)

    body = "\n".join(parts)
    svg_string = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}"'
        f' height="{height}"'
        f' viewBox="{_fmt(min_x)} {_fmt(min_y)} {_fmt(width)} {_fmt(height)}">'
        f'{_MARKER_DEFS}'
        f'<rect x="{_fmt(min_x)}" y="{_fmt(min_y)}" width="{_fmt(width)}"'
        f' height="{_fmt(height)}" fill="#FFFFFF"/>\n{body}</svg>'
    )
    return svg_string.encode("utf-8")


def _clip_t(
    a: tuple[float, float],
    b: tuple[float, float],
    rect: _Cell,
    origin: tuple[float, float],
) -> float:
    """Clip parameter where segment a->b leaves rect's border.

    Per spec: per-axis exit t (only when heading toward that border), take
    the LARGER (last border crossing); axes that do not cross count as 1.
    """
    ax, ay = a
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    rx, ry = origin

    def axis_t(delta: float, lo: float, hi: float, start: float) -> float:
        if delta == 0:
            return 1.0
        edge = lo if delta < 0 else hi
        t = (edge - start) / delta
        if t > 0 and t <= 1:
            return t
        return 1.0

    t_x = axis_t(dx, rx, rx + rect.w, ax)
    t_y = axis_t(dy, ry, ry + rect.h, ay)
    return max(t_x, t_y)


__all__ = [
    "EdgeOverlap",
    "audit_edge_overlaps",
    "collect_style_definitions",
    "expand_style",
    "normalize_drawio_document",
    "render_svg",
    "repair_mxgraph_xml",
    "style_dict",
]
