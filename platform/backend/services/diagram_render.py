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
import re
import xml.etree.ElementTree as ET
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


def _separate_overlapping_icons(root_element: ET.Element) -> bool:
    """Push bottom-labelled icons apart so their labels never overlap.

    LLM-emitted geometry frequently stacks 78px icons only ~62px (or less)
    apart vertically. Because ``verticalLabelPosition=bottom`` renders the
    label BELOW the glyph — outside the cell's declared height — the label of
    an upper icon lands on top of the icon (or label) beneath it. This pass
    walks same-column icon pairs top-to-bottom and enforces a minimum
    vertical gap that reserves room for the label block. Coordinates are
    relative to each cell's parent, so only cells sharing a parent are
    compared. The vertical gap uses a DYNAMIC label reserve estimated
    from each upper icon's wrapped-label height (_estimate_label_reserve),
    floored at the historical fixed _LABEL_RESERVE_PX. Also widens
    inter-column spacing so labels (which can be 150-200px wide at
    fontSize=14) don't bleed into adjacent columns. Returns True when
    any geometry was modified.
    """
    # Group bottom-label icons by (parent, absolute-ish column via x).
    from collections import defaultdict

    columns: dict[tuple[str, float], list[ET.Element]] = defaultdict(list)
    for cell in root_element.iter("mxCell"):
        if not _is_bottom_label_icon(cell):
            continue
        geo = _cell_geometry(cell)
        if geo is None:
            continue
        x, y, w, h = geo
        # Bucket by parent id + rounded x so near-aligned columns group
        # together; a 40px tolerance keeps hand-placed offsets intact.
        columns[(cell.get("parent") or "", round(x / 40.0))].append(cell)

    changed = False
    for cells in columns.values():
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

    # Widen inter-column spacing: labels at fontSize=14 can be 150-200px
    # wide; columns spaced less than that apart cause horizontal bleed.
    # Enforce a minimum gap between column x-origins within the same
    # parent. Columns are processed left-to-right and each column's final
    # x becomes max(original_x, previous_final_x + min_gap). Shifting
    # everything right of a threshold instead would just translate the
    # whole cluster and preserve its internal gaps.
    col_xs: dict[str, set[float]] = defaultdict(set)
    for cell in root_element.iter("mxCell"):
        if not _is_bottom_label_icon(cell):
            continue
        geo = _cell_geometry(cell)
        if geo is None:
            continue
        col_xs[cell.get("parent") or ""].add(geo[0])

    for parent, xs in col_xs.items():
        uniq = sorted(xs)
        if len(uniq) < 2:
            continue
        targets: dict[float, float] = {}
        prev_final: float | None = None
        for x in uniq:
            final_x = x if prev_final is None else max(x, prev_final + _MIN_COL_GAP_PX)
            targets[x] = final_x
            prev_final = final_x
        if all(targets[x] == x for x in uniq):
            continue
        for cell in root_element.iter("mxCell"):
            if not _is_bottom_label_icon(cell):
                continue
            if (cell.get("parent") or "") != parent:
                continue
            geo = _cell_geometry(cell)
            if geo is None:
                continue
            x = geo[0]
            final_x = targets.get(x)
            if final_x is not None and final_x != x:
                geo_elem = next(
                    c
                    for c in cell
                    if isinstance(c.tag, str)
                    and c.tag.split("}")[-1] == "mxGeometry"
                    and c.get("as") == "geometry"
                )
                geo_elem.set("x", str(int(final_x)))
                changed = True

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
    # Positions and label widths are final here -- rewrite edges to
    # obstacle-clean routes BEFORE the byte-identity check so routing
    # counts as a change.
    if _route_edges_obstacle_aware(parsed):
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

    # Positions/label widths final: rewrite edges to obstacle-clean routes
    # (hard rule: arrows never overlap icons or label text). Fragments are
    # always re-serialized below, so the return value is unused here.
    _route_edges_obstacle_aware(parsed)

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
    and container/group shapes (style contains "container=1" or
    "shape=mxgraph.aws4.group"); edges = cells with ``edge="1"`` or both
    ``source`` and ``target`` present. Raises ValueError on unparseable
    input (callers normalize first). Used by the Celery worker as an
    under-connection backstop for structurally valid but link-sparse
    diagrams.
    """
    try:
        parsed = ET.fromstring(document)
    except ET.ParseError as exc:
        raise ValueError(f"unparseable diagram xml: {exc}") from exc
    components = 0
    edges = 0
    for cell in parsed.iter("mxCell"):
        if cell.get("edge") == "1" or (cell.get("source") and cell.get("target")):
            edges += 1
            continue
        if cell.get("id") in ("0", "1"):
            continue
        style = cell.get("style", "")
        if "container=1" in style or "shape=mxgraph.aws4.group" in style:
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
    """One audited edge whose simulated polyline crosses an obstacle.

    ``overlaps`` holds sorted ``(box owner id, kind)`` pairs; kind is
    ``"icon"`` or ``"label"``. An edge's own source/target boxes and
    labels are exempt and never reported.
    """

    edge_id: str
    source_id: str
    target_id: str
    overlaps: tuple[tuple[str, str], ...]


def _collect_obstacle_boxes(root_element: ET.Element) -> list[ObstacleBox]:
    """Icon + bottom-label obstacle boxes in ABSOLUTE coordinates.

    Mirrors the reference auditor's box collection: every non-edge cell with
    positive geometry emits an ``"icon"`` box at its absolute origin (parent
    chain walk via :meth:`_Cell.abs_origin`), minus container/group shapes
    using the same exclusion rule as :func:`count_diagram_connections`
    (``container=1`` or ``shape=mxgraph.aws4.group``). Bottom-labelled AWS
    icons additionally emit a ``"label"`` box: label width centered on the
    icon, top edge 4px below the icon bottom, height from
    :func:`_estimate_label_reserve`.
    """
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
        if "container=1" in raw_style or "shape=mxgraph.aws4.group" in raw_style:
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


def _audit_float(style: dict[str, str], key: str) -> float:
    """Parse an anchor-fraction style token, defaulting to center (0.5)."""
    try:
        return float(style.get(key, "0.5"))
    except ValueError:
        return 0.5


def audit_edge_overlaps(
    document: str | ET.Element, tolerance_px: float = 0.5
) -> list[EdgeOverlap]:
    """Audit a diagram document for edges crossing icons or label text.

    Accepts a full mxfile/mxGraphModel document string (or an already
    parsed root element). Simulates each edge's route exactly the way draw.io
    renders it: boundary anchors from ``exitX/exitY/entryX/entryY`` fractions
    of the source/target geometry, then the stored ``<Array as="points">``
    waypoints resolved through the edge's PARENT abs-origin, then H-then-V
    orthogonalization (a no-op for fully axis-aligned polylines). Every
    segment is tested against every obstacle box (see
    :func:`_collect_obstacle_boxes`) inflated by ``tolerance_px``; the
    edge's own source/target boxes and labels are exempt. Edges with
    unresolvable endpoints are skipped. Raises ValueError on unparseable
    string input, like :func:`count_diagram_connections`.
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

    overlaps: list[EdgeOverlap] = []
    for elem in parsed.iter("mxCell"):
        if elem.get("edge") != "1" and not (
            elem.get("source") and elem.get("target")
        ):
            continue
        sid = elem.get("source")
        tid = elem.get("target")
        if not sid or not tid or sid not in by_id or tid not in by_id:
            continue
        src = by_id[sid]
        dst = by_id[tid]
        if src.w <= 0 or src.h <= 0 or dst.w <= 0 or dst.h <= 0:
            continue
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
        # H-then-V orthogonalization (reference-auditor semantics); no-op
        # for the aligned polylines the router emits.
        ortho = [pts[0]]
        for a, b in zip(pts, pts[1:]):
            if abs(a[0] - b[0]) > 1e-6 and abs(a[1] - b[1]) > 1e-6:
                ortho.append((b[0], a[1]))
            ortho.append(b)
        hits: set[tuple[str, str]] = set()
        for box in boxes:
            if box.owner_id in (sid, tid):
                continue
            for i in range(len(ortho) - 1):
                if segment_hits_box(ortho[i], ortho[i + 1], box, tolerance_px):
                    hits.add((box.owner_id, box.kind))
                    break
        if hits:
            overlaps.append(
                EdgeOverlap(elem.get("id", ""), sid, tid, tuple(sorted(hits)))
            )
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
