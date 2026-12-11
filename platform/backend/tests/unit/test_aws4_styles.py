# SPDX-License-Identifier: MPL-2.0
"""Unit tests for services/aws4_styles.py — canonical AWS4 style normalization.

Root cause covered: LLM-emitted bare ``shape=mxgraph.aws4.<service>`` styles
are unregistered draw.io shape names and render as plain rectangles (no AWS
logos). The normalizer must rewrite them into the canonical
``resourceIcon;resIcon=`` wrapper form used by draw.io's own reference
diagrams, with brand tile colors, and must never touch registered classes.
"""

import pytest

from services.aws4_styles import (
    REGISTERED_AWS4_SHAPES,
    canonical_icon_style,
    resolve_service,
    tile_color,
    upgrade_aws4_style,
    upgrade_aws4_xml,
)


class TestUpgradeStyle:
    def test_bare_service_shape_rewritten_to_canonical(self):
        style = (
            "shape=mxgraph.aws4.cognito;verticalLabelPosition=bottom;"
            "verticalAlign=top;align=center;html=1"
        )
        out = upgrade_aws4_style(style)
        assert "shape=mxgraph.aws4.resourceIcon" in out
        assert "resIcon=mxgraph.aws4.cognito" in out
        # security/identity family color
        assert "fillColor=#DD344C" in out
        assert "strokeColor=#ffffff" in out
        assert "aspect=fixed" in out
        assert "points=[[0,0,0]" in out
        assert "sketch=0" in out

    def test_registered_classes_untouched(self):
        for name in sorted(REGISTERED_AWS4_SHAPES):
            style = f"shape=mxgraph.aws4.{name};fillColor=none;"
            assert upgrade_aws4_style(style) == style

    def test_group_with_gricon_untouched(self):
        style = (
            "shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_region;"
            "strokeColor=#00A4A6;fillColor=none;dashed=1;"
        )
        assert upgrade_aws4_style(style) == style

    def test_already_canonical_is_idempotent(self):
        once = upgrade_aws4_style("shape=mxgraph.aws4.lambda_function;html=1")
        twice = upgrade_aws4_style(once)
        assert once == twice
        assert once.count("resIcon=") == 1

    def test_existing_resIcon_not_double_wrapped(self):
        style = (
            "shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.ec2;"
            "fillColor=#ED7100;"
        )
        assert upgrade_aws4_style(style) == style

    def test_non_aws4_styles_untouched(self):
        style = "rounded=1;fillColor=#ffffff;strokeColor=#000000;html=1;"
        assert upgrade_aws4_style(style) == style

    def test_unknown_service_kept_with_default_tile(self):
        out = upgrade_aws4_style("shape=mxgraph.aws4.made_up_service;html=1")
        assert "resIcon=mxgraph.aws4.made_up_service" in out
        assert f"fillColor={tile_color('made_up_service')}" in out


class TestAliasesAndColors:
    @pytest.mark.parametrize(
        "guessed,real",
        [
            ("s3_bucket", "s3"),
            ("route53", "route_53"),
            ("igw", "internet_gateway"),
            ("redis", "elasticache_for_redis"),
            ("dynamodb_table", "dynamodb"),
            ("apigw", "api_gateway"),
            ("lambda_fn", "lambda_function"),
        ],
    )
    def test_alias_resolution(self, guessed, real):
        assert resolve_service(guessed) == real

    def test_unmapped_name_passes_through(self):
        assert resolve_service("lambda_function") == "lambda_function"

    @pytest.mark.parametrize(
        "service,color",
        [
            ("ec2", "#ED7100"),
            ("s3", "#7AA116"),
            ("dynamodb", "#C925D1"),
            ("bedrock", "#01A88D"),
            ("user", "#232F3D"),
        ],
    )
    def test_reference_brand_colors(self, service, color):
        # Values confirmed against next-ai-draw-io lib/cached-responses.ts.
        assert tile_color(service) == color

    def test_canonical_style_matches_reference_template_keys(self):
        style = canonical_icon_style("ec2")
        for key in (
            "sketch=0",
            "outlineConnect=0",
            "fontColor=#232F3E",
            "fillColor=#ED7100",
            "strokeColor=#ffffff",
            "dashed=0",
            "verticalLabelPosition=bottom",
            "verticalAlign=top",
            "align=center",
            "html=1",
            "fontSize=14",
            "aspect=fixed",
            "shape=mxgraph.aws4.resourceIcon",
            "resIcon=mxgraph.aws4.ec2",
            "rounded=1",
        ):
            assert key in style, f"missing {key}"


class TestUpgradeXml:
    def test_rewrites_every_style_attribute(self):
        xml = (
            '<mxCell id="a" style="shape=mxgraph.aws4.cognito;html=1" vertex="1"/>'
            '<mxCell id="b" style="shape=mxgraph.aws4.s3_bucket;html=1" vertex="1"/>'
            '<mxCell id="c" style="rounded=1;html=1" vertex="1"/>'
        )
        out = upgrade_aws4_xml(xml)
        assert "resIcon=mxgraph.aws4.cognito" in out
        assert "resIcon=mxgraph.aws4.s3" in out  # alias applied
        assert "fillColor=#7AA116" in out
        # non-aws4 style untouched
        assert 'style="rounded=1;html=1"' in out

    def test_no_aws4_content_short_circuits(self):
        xml = '<mxCell style="rounded=1;fillColor=#fff"/>'
        assert upgrade_aws4_xml(xml) == xml

    def test_full_fragment_end_to_end(self):
        fragment = (
            '<mxStyle name="icon" value="verticalLabelPosition=bottom;'
            'verticalAlign=top;align=center;html=1;"/>\n'
            '<mxCell id="v1" value="items" style="icon;'
            'shape=mxgraph.aws4.dynamodb" vertex="1" parent="1">'
            '<mxGeometry x="10" y="10" width="78" height="78" as="geometry"/>'
            "</mxCell>"
        )
        # NOTE: named-style tokens are expanded later by normalize_drawio_document;
        # the bare shape token inside the style attribute is still rewritten here.
        out = upgrade_aws4_xml(fragment)
        assert "resIcon=mxgraph.aws4.dynamodb" in out
