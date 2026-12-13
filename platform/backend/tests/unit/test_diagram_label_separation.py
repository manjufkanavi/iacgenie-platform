# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the icon-label separation pass in services/diagram_render.py.

Root cause covered: LLM-emitted drawio geometry stacks 78px AWS icons with
``verticalLabelPosition=bottom`` only ~62px (or less) apart vertically. The
label renders BELOW the glyph — outside the cell's declared height — so an
upper icon's label lands on the icon beneath it (text-overlap). The
normalizer must push same-column bottom-labelled icons apart so each label
block has reserved room.
"""

import xml.etree.ElementTree as ET

from services.diagram_render import normalize_drawio_document

_ICON_STYLE = (
    "sketch=0;outlineConnect=0;fontColor=#232F3E;strokeColor=#ffffff;"
    "dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;"
    "fontSize=14;aspect=fixed;shape=mxgraph.aws4.resourceIcon;rounded=1;"
    "fillColor=#C925D1;resIcon=mxgraph.aws4.rds_postgresql_instance"
)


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


class TestIconLabelSeparation:
    def test_tight_column_icons_pushed_apart(self):
        # Two 78px icons 62px apart vertically (the real-world failure case).
        fragment = (
            f'<mxCell id="a" value="RDS PostgreSQL\\napp-postgres" style="{_ICON_STYLE}"'
            ' x="476" y="370" w="78" h="78" vertex="1" parent="1"/>'
            f'<mxCell id="b" value="App Auto Scaling\\ncpu-target" style="{_ICON_STYLE}"'
            ' x="476" y="470" w="78" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        y_a = _geo_y(doc, "a")
        y_b = _geo_y(doc, "b")
        # Label reserve is 56px below the icon bottom (370+78=448 -> >=504).
        assert y_b >= y_a + 78 + 50, f"icon b not pushed clear of icon a's label: {y_a} -> {y_b}"

    def test_well_spaced_icons_untouched(self):
        # 200px gap already clears any label block — geometry must not move.
        fragment = (
            f'<mxCell id="a" value="X" style="{_ICON_STYLE}"'
            ' x="100" y="100" w="78" h="78" vertex="1" parent="1"/>'
            f'<mxCell id="b" value="Y" style="{_ICON_STYLE}"'
            ' x="100" y="300" w="78" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        assert _geo_y(doc, "a") == 100.0
        assert _geo_y(doc, "b") == 300.0

    def test_different_columns_not_compared(self):
        # Same y-band but different x columns must NOT be pushed apart.
        fragment = (
            f'<mxCell id="a" value="X" style="{_ICON_STYLE}"'
            ' x="100" y="100" w="78" h="78" vertex="1" parent="1"/>'
            f'<mxCell id="b" value="Y" style="{_ICON_STYLE}"'
            ' x="400" y="120" w="78" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        assert _geo_y(doc, "a") == 100.0
        assert _geo_y(doc, "b") == 120.0

    def test_container_labels_not_moved(self):
        # Group/container shapes (no resourceIcon) keep their geometry even
        # when they sit in the same column band as icons.
        container = (
            'shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_region;'
            'strokeColor=#00A4A6;fillColor=none;container=1;verticalAlign=top;'
            'align=left;'
        )
        fragment = (
            f'<mxCell id="vpc" value="VPC" style="{container}"'
            ' x="240" y="20" w="550" h="550" vertex="1" parent="1"/>'
            f'<mxCell id="ic" value="IGW" style="{_ICON_STYLE}"'
            ' x="476" y="45" w="78" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        assert _geo_y(doc, "vpc") == 20.0

    def test_tight_columns_widened_independently(self):
        # Regression: the first horizontal pass shifted everything right of
        # a threshold, which translated the whole cluster and preserved its
        # internal gaps (30/80/70px stayed tight). Columns must be separated
        # one-by-one so EVERY consecutive gap reaches the minimum.
        fragment = (
            f'<mxCell id="a" value="S3" style="{_ICON_STYLE}"'
            ' x="1230" y="40" w="78" h="78" vertex="1" parent="region"/>'
            f'<mxCell id="b" value="Crawler" style="{_ICON_STYLE}"'
            ' x="1350" y="40" w="78" h="78" vertex="1" parent="region"/>'
            f'<mxCell id="c" value="Catalog" style="{_ICON_STYLE}"'
            ' x="1380" y="40" w="78" h="78" vertex="1" parent="region"/>'
            f'<mxCell id="d" value="KMS" style="{_ICON_STYLE}"'
            ' x="1460" y="40" w="78" h="78" vertex="1" parent="region"/>'
        )
        doc = normalize_drawio_document(fragment)
        xs = sorted(_geo_x(doc, cid) for cid in ("a", "b", "c", "d"))
        gaps = [xs[i + 1] - xs[i] for i in range(len(xs) - 1)]
        assert all(g >= 220 for g in gaps), f"column gaps not widened: {xs} gaps={gaps}"

    def test_wide_columns_untouched_horizontally(self):
        # Columns already >= 220px apart must not move at all.
        fragment = (
            f'<mxCell id="a" value="X" style="{_ICON_STYLE}"'
            ' x="10" y="40" w="78" h="78" vertex="1" parent="region"/>'
            f'<mxCell id="b" value="Y" style="{_ICON_STYLE}"'
            ' x="500" y="40" w="78" h="78" vertex="1" parent="region"/>'
        )
        doc = normalize_drawio_document(fragment)
        assert _geo_x(doc, "a") == 10.0
        assert _geo_x(doc, "b") == 500.0

class TestLabelStyleNormalization:
    """Bug B (horizontal): bottom-label styles must carry whiteSpace=wrap and
    labelWidth so wrapped labels stay inside their own column lane."""

    def test_bottom_label_icons_get_wrap_and_label_width(self):
        fragment = (
            f'<mxCell id="a" value="X" style="{_ICON_STYLE}"'
            ' x="100" y="100" w="78" h="78" vertex="1" parent="1"/>'
            f'<mxCell id="b" value="Y" style="{_ICON_STYLE}"'
            ' x="400" y="100" w="78" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        icons = [
            c
            for c in ET.fromstring(doc).iter("mxCell")
            if "shape=mxgraph.aws4.resourceIcon" in c.get("style", "")
        ]
        assert len(icons) == 2
        for cell in icons:
            style = cell.get("style", "")
            assert "whiteSpace=wrap" in style, style
            assert "labelWidth=160" in style, style

    def test_model_supplied_label_width_preserved(self):
        style = _ICON_STYLE + ";labelWidth=200"
        fragment = (
            f'<mxCell id="a" value="X" style="{style}"'
            ' x="100" y="100" w="78" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        root = ET.fromstring(doc)
        cell_a = next(c for c in root.iter("mxCell") if c.get("id") == "a")
        out_style = cell_a.get("style", "")
        # Model-supplied value kept exactly once; wrap token still added.
        assert out_style.count("labelWidth=") == 1
        assert "labelWidth=200" in out_style
        assert "whiteSpace=wrap" in out_style

    def test_style_normalization_idempotent(self):
        fragment = (
            f'<mxCell id="a" value="X" style="{_ICON_STYLE}"'
            ' x="100" y="100" w="78" h="78" vertex="1" parent="1"/>'
            f'<mxCell id="b" value="Y" style="{_ICON_STYLE}"'
            ' x="400" y="100" w="78" h="78" vertex="1" parent="1"/>'
        )
        once = normalize_drawio_document(fragment)
        twice = normalize_drawio_document(once)
        assert twice == once
        for cell in ET.fromstring(twice).iter("mxCell"):
            style = cell.get("style", "")
            if "whiteSpace=" in style:
                assert style.count("whiteSpace=") == 1, style

    def test_full_document_path_normalizes_styles(self):
        doc_in = (
            '<mxfile host="t" type="device"><diagram id="d" name="Page-1">'
            '<mxGraphModel dx="800" dy="600" grid="1" gridSize="10" guides="1" '
            'tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1" '
            'pageWidth="1600" pageHeight="1200" math="0" shadow="0"><root>'
            '<mxCell id="0"/>'
            '<mxCell id="1" parent="0"/>'
            f'<mxCell id="a" value="RDS app" style="{_ICON_STYLE}"'
            ' vertex="1" parent="1">'
            '<mxGeometry x="10" y="20" width="78" height="78" as="geometry"/>'
            "</mxCell>"
            "</root></mxGraphModel></diagram></mxfile>"
        )
        out = normalize_drawio_document(doc_in)
        assert "whiteSpace=wrap" in out
        assert "labelWidth=160" in out
        # Still a valid document (exercises _repair_full_document).
        assert ET.fromstring(out).tag == "mxfile"


class TestDynamicLabelReserve:
    """Bug B (vertical): the reserve below an icon grows with its wrapped
    label height instead of the fixed 56px floor."""

    def test_dynamic_reserve_multiline_label(self):
        # Four ~30-char segments -> 2 wrapped lines each at labelWidth=160
        # / fontSize=14 (21 chars/line) => 8 lines * 16.8px + 8px = 142.4px,
        # strictly more than the old 56px floor.
        seg = "abcdefghijklmnopqrstuvwxyz012345"[:30]
        long_label = "&lt;br&gt;".join([seg] * 4)
        fragment = (
            f'<mxCell id="a" value="{long_label}" style="{_ICON_STYLE}"'
            ' x="476" y="100" w="78" h="78" vertex="1" parent="1"/>'
            f'<mxCell id="b" value="Lower" style="{_ICON_STYLE}"'
            ' x="476" y="100" w="78" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        y_a = _geo_y(doc, "a")
        y_b = _geo_y(doc, "b")
        expected = 8 * 14 * 1.2 + 8.0  # 142.4
        gap = y_b - (y_a + 78)
        assert gap >= expected - 1, f"reserve too small: {gap} < {expected}"
        assert gap > 56, "dynamic reserve did not exceed the fixed floor"

    def test_short_label_keeps_floor_reserve(self):
        # Single short segment -> estimated 24.8px clamps to the 56px floor:
        # push distance stays exactly 56 (byte-identical legacy behaviour).
        fragment = (
            f'<mxCell id="a" value="ALB" style="{_ICON_STYLE}"'
            ' x="476" y="100" w="78" h="78" vertex="1" parent="1"/>'
            f'<mxCell id="b" value="API" style="{_ICON_STYLE}"'
            ' x="476" y="100" w="78" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        assert _geo_y(doc, "b") == _geo_y(doc, "a") + 78 + 56

    def test_label_width_consistent_with_column_gap(self):
        # Bottom labels center on the icon (+/- labelWidth/2); adjacent
        # column centers are >= _MIN_COL_GAP_PX apart, so keeping the label
        # box at most gap-40 wide guarantees >=60px clearance.
        from services.diagram_render import _LABEL_WIDTH_PX, _MIN_COL_GAP_PX

        assert _LABEL_WIDTH_PX <= _MIN_COL_GAP_PX - 40


class TestEdgeParentDefaulting:
    """Step 5 hardening: parentless fragment edges default to the layer root."""

    def test_edge_without_parent_gets_root_parent(self):
        fragment = (
            f'<mxCell id="a" value="A" style="{_ICON_STYLE}"'
            ' x="100" y="100" w="78" h="78" vertex="1" parent="1"/>'
            f'<mxCell id="b" value="B" style="{_ICON_STYLE}"'
            ' x="400" y="100" w="78" h="78" vertex="1" parent="1"/>'
            '<mxCell id="e1" edge="1" source="a" target="b"'
            ' style="edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;"/>'
            '<mxCell id="e2" edge="1" source="a" target="b" parent="vpc"'
            ' style="edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;"/>'
        )
        doc = normalize_drawio_document(fragment)
        parents = {
            c.get("id"): c.get("parent")
            for c in ET.fromstring(doc).iter("mxCell")
        }
        assert parents["e1"] == "1"
        # Explicit parents are never touched.
        assert parents["e2"] == "vpc"
