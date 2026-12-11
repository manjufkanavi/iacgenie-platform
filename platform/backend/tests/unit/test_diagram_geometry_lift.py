# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the geometry lift in services/diagram_render.py.

Root cause covered: LLM-emitted drawio cells often carry geometry as plain
mxCell ATTRIBUTES (x/y/w/h). draw.io's codec only reads geometry from an
``<mxGeometry as="geometry">`` child element — attribute-form cells decode
with degenerate bounds, so stencil artwork (AWS logos) never paints and the
layout collapses. ``normalize_drawio_document`` must lift those attributes
into a proper child element, for both fragments and full documents, while
leaving well-formed input byte-identical.
"""

import xml.etree.ElementTree as ET

from services.diagram_render import normalize_drawio_document


class TestGeometryLift:
    def test_fragment_attribute_geometry_becomes_child(self):
        fragment = (
            '<mxCell id="v1" value="lambda" '
            'style="shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.lambda;" '
            'x="400" y="80" w="66" h="78" vertex="1" parent="1"/>'
        )
        doc = normalize_drawio_document(fragment)
        assert "<mxGeometry" in doc
        assert 'as="geometry"' in doc
        assert 'width="66"' in doc
        assert 'height="78"' in doc
        assert 'x="400"' in doc
        # attributes must be gone from the mxCell tag itself
        cell_tag = doc.split(">", 1)[0]
        assert " w=" not in doc.split("<mxGeometry")[0].split("<mxCell")[1]

    def test_full_document_attribute_geometry_lifted(self):
        doc_in = (
            '<mxfile host="t" type="device"><diagram id="d" name="Page-1">'
            '<mxGraphModel dx="800" dy="600" grid="1" gridSize="10" guides="1" '
            'tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1" '
            'pageWidth="1600" pageHeight="1200" math="0" shadow="0"><root>'
            '<mxCell id="0"/>'
            '<mxCell id="1" parent="0"/>'
            '<mxCell id="a" value="x" style="rounded=1" x="10" y="20" '
            'w="30" h="40" vertex="1" parent="1"/>'
            "</root></mxGraphModel></diagram></mxfile>"
        )
        out = normalize_drawio_document(doc_in)
        assert "<mxGeometry" in out
        assert 'width="30"' in out and 'height="40"' in out
        assert 'x="10"' in out and 'y="20"' in out
        # still a valid document
        parsed = ET.fromstring(out)
        assert parsed.tag == "mxfile"

    def test_wellformed_document_passes_through_untouched(self):
        doc_in = (
            '<mxfile host="t" type="device"><diagram id="d" name="Page-1">'
            '<mxGraphModel dx="800" dy="600" grid="1" gridSize="10" guides="1" '
            'tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1" '
            'pageWidth="1600" pageHeight="1200" math="0" shadow="0"><root>'
            '<mxCell id="0"/>'
            '<mxCell id="1" parent="0"/>'
            '<mxCell id="a" value="x" style="rounded=1" vertex="1" parent="1">'
            '<mxGeometry x="10" y="20" width="30" height="40" as="geometry"/>'
            "</mxCell></root></mxGraphModel></diagram></mxfile>"
        )
        # byte-identical: nothing to lift
        assert normalize_drawio_document(doc_in) == doc_in

    def test_existing_geometry_child_not_duplicated(self):
        fragment = (
            '<mxCell id="v1" value="x" style="rounded=1" vertex="1" parent="1">'
            '<mxGeometry x="5" y="6" width="7" height="8" as="geometry"/>'
            "</mxCell>"
        )
        doc = normalize_drawio_document(fragment)
        assert doc.count("<mxGeometry") == 1

    def test_lifted_geometry_survives_render_svg(self):
        # End-to-end sanity: lifted docs still render (no crash, non-empty).
        from services.diagram_render import render_svg

        fragment = (
            '<mxCell id="v1" value="x" '
            'style="shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.ec2;" '
            'x="0" y="0" w="78" h="78" vertex="1" parent="1"/>'
        )
        svg = render_svg(normalize_drawio_document(fragment))
        assert svg.startswith(b"<svg") or b"<svg" in svg[:200]
