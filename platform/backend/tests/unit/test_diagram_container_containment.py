# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the container-containment pass.

Pins the guarantee that container/group rectangles ENCLOSE their icons:
the horizontal-widening pass spreads bottom-label icons along absolute
x-lanes across ALL parents, which can push an icon out past its parent
container's fixed width; the containment pass then grows container rects
(right/bottom only -- never x/y, which would move descendants) so no
outline ever crosses an icon square or its hanging label.
"""

import os
import xml.etree.ElementTree as ET

import pytest

from services.diagram_render import (
    _bottom_label_records,
    audit_edge_overlaps,
    container_border_rects,
    label_crosses_container_border,
    normalize_drawio_document,
)

_INVENTORY_ARTIFACT = os.path.expanduser(
    "~/.hermes/cache/scratch/inventory_diagram.drawio"
)

_ICON_STYLE = (
    "sketch=0;outlineConnect=0;fontColor=#232F3E;strokeColor=#ffffff;"
    "dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;"
    "fontSize=14;aspect=fixed;shape=mxgraph.aws4.resourceIcon;rounded=1;"
    "fillColor=#C925D1;resIcon=mxgraph.aws4.kinesis_data_streams"
)

_CONTAINER_STYLE = (
    "shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_region;"
    "strokeColor=#00A4A6;fillColor=none;container=1;verticalAlign=top;"
    "align=left;"
)


def _icon(cid: str, x: int, y: int, value: str, parent: str = "1") -> str:
    return (
        f'<mxCell id="{cid}" value="{value}" style="{_ICON_STYLE}"'
        f' x="{x}" y="{y}" w="78" h="78" vertex="1" parent="{parent}"/>'
    )


def _container(
    cid: str, x: int, y: int, w: int, h: int, parent: str = "1"
) -> str:
    return (
        f'<mxCell id="{cid}" value="grp" style="{_CONTAINER_STYLE}"'
        f' x="{x}" y="{y}" w="{w}" h="{h}" vertex="1" parent="{parent}"/>'
    )


def _geo_map(doc: str) -> dict[str, tuple[float, float, float, float]]:
    """``{id: (x, y, w, h)}`` of every vertex cell (geometry child or attrs)."""
    out: dict[str, tuple[float, float, float, float]] = {}
    for cell in ET.fromstring(doc).iter("mxCell"):
        geo = cell.find('mxGeometry[@as="geometry"]')
        src_elem = geo if geo is not None else cell
        out[cell.get("id", "")] = (
            float(src_elem.get("x", 0)),
            float(src_elem.get("y", 0)),
            float(src_elem.get("width", src_elem.get("w", 0))),
            float(src_elem.get("height", src_elem.get("h", 0))),
        )
    return out


def _border(doc: str, cid: str) -> tuple[float, float, float, float]:
    for bid, bx, by, bw, bh in container_border_rects(ET.fromstring(doc)):
        if bid == cid:
            return bx, by, bw, bh
    raise AssertionError(f"container {cid} not found")


def _encloses(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
) -> bool:
    ox, oy, ow, oh = outer
    ix, iy, iw, ih = inner
    return (
        ix >= ox
        and iy >= oy
        and ix + iw <= ox + ow
        and iy + ih <= oy + oh
    )


def _widening_fixture() -> str:
    """Region container + two icons whose near-miss lanes force a widening.

    Icon ``a`` sits at abs x=100 (rel 60 inside the region); icon ``b`` at
    abs x=310 opens a fresh column (310 > 100 + 120 + 78) but the 210px
    lane gap is below _MIN_COL_GAP_PX, so ``b`` gets pushed RIGHT to 320 --
    past the region's fixed right edge (40 + 300 = 340 vs icon right 398
    and label right 439). Containment must grow the region to enclose it.
    """
    return (
        _container("region", 40, 40, 300, 200)
        + _icon("a", 60, 60, "Alpha", parent="region")
        + _icon("b", 270, 120, "Beta", parent="region")
    )


class TestContainIconsInContainers:
    def test_icon_pushed_out_of_container_gets_contained(self):
        doc = normalize_drawio_document(_widening_fixture())
        geo = _geo_map(doc)
        # The widening pass ran: b's ABSOLUTE x landed on its 320 lane.
        abs_b = {rec[0].get("id"): rec[2] for rec in _bottom_label_records(
            ET.fromstring(doc)
        )}
        assert abs_b["b"] == 320.0
        # The container GREW to enclose the pushed-out icon + label.
        assert geo["region"][2] > 300.0, "region width did not grow"
        rx, ry, rw, rh = _border(doc, "region")
        icon_b = (geo["b"][0], geo["b"][1], 78.0, 78.0)
        assert icon_b[0] + icon_b[2] <= rx + rw, "icon escapes right edge"
        labels = {
            rec[0].get("id"): rec[4] for rec in _bottom_label_records(
                ET.fromstring(doc)
            )
        }
        lb = labels["b"]
        assert lb[0] >= rx and lb[0] + lb[2] <= rx + rw, "label escapes right"
        assert lb[1] >= ry and lb[1] + lb[3] <= ry + rh, "label escapes bottom"
        assert audit_edge_overlaps(doc) == []

    def test_nested_containers_grow_bottom_up(self):
        # region > vpc > subnet with an icon pushed right past the subnet:
        # deepest-first growth must give region >= vpc >= subnet >= icons.
        frag = (
            _container("region", 40, 40, 200, 160)
            + _container("vpc", 10, 10, 150, 120, parent="region")
            + _container("subnet", 10, 10, 120, 80, parent="vpc")
            + _icon("ia", 30, 10, "InAlpha", parent="subnet")
            + _icon("ib", 230, 10, "InBeta", parent="subnet")
        )
        doc = normalize_drawio_document(frag)
        root = ET.fromstring(doc)
        borders = {bid: (bx, by, bw, bh) for bid, bx, by, bw, bh in
                   container_border_rects(root)}
        assert borders["subnet"][2] > 120.0, "subnet did not grow"
        assert _encloses(borders["region"], borders["vpc"])
        assert _encloses(borders["vpc"], borders["subnet"])
        for rec in _bottom_label_records(root):
            cid = rec[0].get("id")
            if cid not in ("ia", "ib"):
                continue
            ax, ay = rec[2], rec[3]
            icon_box = (ax, ay, rec[1][2], rec[1][3])
            assert _encloses(borders["subnet"], icon_box), f"{cid} escapes"
            assert _encloses(borders["subnet"], rec[4]), f"{cid} label escapes"
        assert audit_edge_overlaps(doc) == []

    def test_idempotent_containment(self):
        once = normalize_drawio_document(_widening_fixture())
        twice = normalize_drawio_document(once)
        assert twice == once, "containment is not idempotent"

    def test_no_growth_when_already_inside(self):
        # Icon well inside a large container: geometry must stay UNCHANGED.
        frag = _container("big", 40, 40, 1000, 800) + _icon(
            "deep", 300, 300, "DeepInside"
        )
        before = _geo_map("<root>" + frag + "</root>")
        doc = normalize_drawio_document(frag)
        after = _geo_map(doc)
        assert after["big"] == before["big"], "container grew unnecessarily"
        assert after["deep"] == before["deep"], "icon moved unnecessarily"
        assert audit_edge_overlaps(doc) == []

    @pytest.mark.skipif(
        not os.path.exists(_INVENTORY_ARTIFACT),
        reason="live inventory_diagram.drawio artifact not present",
    )
    def test_inventory_artifact_replay(self):
        # Acceptance gate: the live artifact that audited with 2 cborder
        # violations (labels crossing the pr / region borders) must now
        # replay fully clean.
        xml = open(_INVENTORY_ARTIFACT).read()
        doc = normalize_drawio_document(xml)
        violations = audit_edge_overlaps(doc)
        print(f"inventory_diagram.drawio replay violations: {len(violations)}")
        assert violations == [], f"replay still violates: {violations}"
