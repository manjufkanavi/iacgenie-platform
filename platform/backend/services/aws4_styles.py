# SPDX-License-Identifier: MPL-2.0
"""Canonical AWS4 draw.io style normalization.

Root cause this fixes: draw.io registers only five ``mxgraph.aws4.*`` shape
classes (``group``, ``group2``, ``groupCenter``, ``productIcon``,
``resourceIcon`` -- see the vendored ``shapes/mxAWS4.js``). Individual service
icons MUST be referenced through the wrapper form::

    shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.<service>;...

LLMs (and hand-written prompts) frequently emit the bare form
``shape=mxgraph.aws4.<service>`` instead. An unregistered shape name makes
the renderer fall back to a plain rectangle -- no AWS logo anywhere, in the
editor, the viewer, or any SVG export. ``upgrade_aws4_xml`` deterministically
rewrites bare service shapes into the canonical wrapper form with the exact
style template the upstream project's own reference diagrams use
(next-ai-draw-io ``lib/cached-responses.ts``), including brand tile colors.

Stencil artwork ships inside the sidecar's drawio bundle
(``js/stencils.min.js`` -> embedded ``aws4.xml``, ~1050 stencils); no network
or extra assets are needed at render time.
"""

from __future__ import annotations

import re

#: Shape classes actually registered by shapes/mxAWS4.js -- never rewritten.
REGISTERED_AWS4_SHAPES = frozenset(
    {"group", "group2", "groupCenter", "productIcon", "resourceIcon"}
)

#: Connection-point array from the upstream reference style (enables clean
#: orthogonal edge attachment on icon tiles).
_POINTS = (
    "[[0,0,0],[0.25,0,0],[0.5,0,0],[0.75,0,0],[1,0,0],[0,1,0],"
    "[0.25,1,0],[0.5,1,0],[0.75,1,0],[1,1,0],[0,0.25,0],[0,0.5,0],"
    "[0,0.75,0],[1,0.25,0],[1,0.5,0],[1,0.75,0]]"
)

#: Brand tile colors. Values confirmed against the upstream reference
#: diagrams (ec2/s3/bedrock/dynamodb/user); remaining families follow the
#: official AWS Architecture Icons category palette. Unknown services fall
#: back to AWS dark navy (#232F3E) -- white glyphs on navy still read as a
#: proper AWS tile.
_DEFAULT_TILE = "#232F3E"
_TILE_COLORS: dict[str, str] = {
    # Compute (#ED7100)
    "ec2": "#ED7100", "lambda": "#ED7100", "lambda_function": "#ED7100",
    "ecs": "#ED7100", "ecs_service": "#ED7100", "ecs_task": "#ED7100",
    "eks": "#ED7100", "fargate": "#ED7100", "batch": "#ED7100",
    "ecr": "#ED7100", "container_registry_image": "#ED7100",
    "lightsail": "#ED7100", "elastic_beanstalk": "#ED7100",
    "serverless": "#ED7100", "compute": "#ED7100", "instance": "#ED7100",
    "auto_scaling": "#ED7100", "autoscaling": "#ED7100",
    # Storage (#7AA116)
    "s3": "#7AA116", "bucket": "#7AA116", "bucket_with_objects": "#7AA116",
    "elastic_block_store": "#7AA116", "elastic_file_system": "#7AA116",
    "backup": "#7AA116", "storage": "#7AA116", "storage_gateway": "#7AA116",
    "snowball": "#7AA116", "glacier": "#7AA116", "snapshot": "#7AA116",
    "volume": "#7AA116", "file_system": "#7AA116", "file_cache": "#7AA116",
    # Database (#C925D1)
    "dynamodb": "#C925D1", "dynamodb_stream": "#C925D1",
    "rds": "#C925D1", "rds_instance": "#C925D1", "rds_multi_az": "#C925D1",
    "aurora": "#C925D1", "redshift": "#C925D1", "elasticache": "#C925D1",
    "elasticache_for_redis": "#C925D1", "elasticache_for_memcached": "#C925D1",
    "elasticache_for_valkey": "#C925D1", "memorydb_for_redis": "#C925D1",
    "neptune": "#C925D1", "documentdb_elastic_clusters": "#C925D1",
    "keyspaces": "#C925D1", "timestream": "#C925D1", "database": "#C925D1",
    "generic_database": "#C925D1", "db_instance": "#C925D1",
    "sql_primary": "#C925D1", "sql_replica": "#C925D1",
    "rds_postgresql_instance": "#C925D1", "rds_mysql_instance": "#C925D1",
    # Security, Identity & Compliance (#DD344C)
    "cognito": "#DD344C", "role": "#DD344C", "permissions": "#DD344C",
    "identity_and_access_management": "#DD344C", "shield": "#DD344C",
    "waf": "#DD344C", "guardduty": "#DD344C", "inspector": "#DD344C",
    "macie": "#DD344C", "certificate_manager": "#DD344C",
    "secrets_manager": "#DD344C", "key_management_service": "#DD344C",
    "security_hub": "#DD344C", "single_sign_on": "#DD344C",
    "directory_service": "#DD344C", "firewall_manager": "#DD344C",
    "network_firewall": "#DD344C",
    # Management & Governance / Monitoring (#E7157B)
    "cloudwatch": "#E7157B", "cloudwatch_logs": "#E7157B",
    "cloudtrail": "#E7157B", "config": "#E7157B", "monitoring": "#E7157B",
    "metrics": "#E7157B",    "management_console": "#E7157B",
    "trusted_advisor": "#E7157B", "cost_management": "#E7157B",
    "budgets": "#E7157B", "well_architected_tool": "#E7157B",
    "cloudformation": "#E7157B", "opsworks": "#E7157B",
    # Application Integration (#E7157B)
    "sqs": "#E7157B", "sns": "#E7157B", "eventbridge": "#E7157B",
    "step_functions": "#E7157B", "kinesis": "#E7157B",
    "kinesis_data_streams": "#E7157B", "kinesis_data_firehose": "#E7157B",
    "mq": "#E7157B", "appflow": "#E7157B", "api_gateway": "#E7157B",
    "simple_email_service": "#E7157B", "pinpoint": "#E7157B",
    # Machine Learning (#01A88D)
    "bedrock": "#01A88D", "sagemaker": "#01A88D", "comprehend": "#01A88D",
    "rekognition": "#01A88D", "textract": "#01A88D", "translate": "#01A88D",
    "polly": "#01A88D", "lex": "#E7157B", "kendra": "#01A88D",
    "personalize": "#01A88D", "forecast": "#01A88D",
    "fraud_detector": "#01A88D", "transcribe": "#01A88D",
    # Networking & Content Delivery
    "cloudfront": "#8C4FFF", "route_53": "#8C4FFF",
    "global_accelerator": "#8C4FFF", "direct_connect": "#8C4FFF",
    "elastic_load_balancing": "#8C4FFF", "application_load_balancer": "#8C4FFF",
    "network_load_balancer": "#8C4FFF", "classic_load_balancer": "#8C4FFF",
    "vpc": "#8C4FFF", "internet_gateway": "#8C4FFF", "nat_gateway": "#8C4FFF",
    "vpn_gateway": "#8C4FFF", "transit_gateway": "#8C4FFF",
    "customer_gateway": "#8C4FFF", "virtual_gateway": "#8C4FFF",
    "elastic_ip_address": "#8C4FFF", "privatelink": "#8C4FFF",
    "endpoint": "#8C4FFF", "route_table": "#8C4FFF", "security_group": "#8C4FFF",
    # General / people
    "user": "#232F3D", "users": "#232F3D", "client": "#232F3D",
    "internet": "#232F3D", "office_building": "#232F3D",
    "traditional_server": "#232F3D", "corporate_data_center": "#232F3D",
}

#: Model-guessed names -> real stencil names in aws4.xml. Only names that
#: actually exist as stencils may end up in ``resIcon``; anything unmapped is
#: passed through (unknown stencils degrade to a clean colored tile because
#: ``mxShapeAws4ResourceIcon`` paints the tile fill and skips a missing
#: stencil instead of falling back to a bare rectangle).
_NAME_ALIASES: dict[str, str] = {
    "s3_bucket": "s3", "dynamodb_table": "dynamodb", "dynamodb_item": "dynamodb",
    "postgres": "rds_postgresql_instance", "postgresql": "rds_postgresql_instance",
    "mysql": "rds_mysql_instance", "mariadb": "rds_mariadb_instance",
    "oracle": "rds_oracle_instance", "sqlserver": "rds_sql_server_instance",
    "route53": "route_53", "route53_zone": "route_53", "apigw": "api_gateway",
    "apigateway": "api_gateway", "lambda_fn": "lambda_function",
    "lambda_func": "lambda_function", "cw_logs": "cloudwatch_logs",
    "cloudwatch_alarm": "cloudwatch", "secretsmanager": "secrets_manager",
    "secret_manager": "secrets_manager", "parameterstore": "parameter_store",
    "parameter_store": "parameter_store", "kms": "key_management_service",
    "ecr_image": "container_registry_image", "redis": "elasticache_for_redis",
    "elasticache_redis": "elasticache_for_redis", "memcached": "elasticache_for_memcached",
    "igw": "internet_gateway", "nat": "nat_gateway", "ngw": "nat_gateway",
    "sfn": "step_functions", "state_machine": "step_functions",
    "event_bus": "eventbridge", "eventbus": "eventbridge",
    "kinesis_stream": "kinesis_data_streams",
    "kinesis_data_stream": "kinesis_data_streams", "firehose": "kinesis_data_firehose",
    "msk": "managed_streaming_for_kafka", "kafka": "managed_streaming_for_kafka",
    "opensearch": "elasticsearch_service", "es": "elasticsearch_service",
    "acm": "certificate_manager", "ses": "simple_email_service",
    "email": "simple_email_service", "cognito_user_pool": "cognito",
    "user_pool": "cognito", "iam": "identity_and_access_management",
    "iam_role": "role", "iam_roles": "role", "beanstalk": "elastic_beanstalk",
    "efs": "elastic_file_system", "ebs": "elastic_block_store",
    "ebs_volume": "elastic_block_store", "alb": "application_load_balancer",
    "elb": "elastic_load_balancing", "nlb": "network_load_balancer",
    "clb": "classic_load_balancer", "elastic_ip": "elastic_ip_address",
    "eip": "elastic_ip_address", "vpc_endpoint": "endpoint",
    "vpn": "vpn_connection", "site_to_site_vpn": "vpn_connection",
    "mobilehub": "mobile_hub", "location": "location_service",
    "building": "office_building", "server": "ec2", "servers": "instances",
    "ec2_instance": "ec2", "vm": "ec2", "database_instance": "db_instance",
    "cache_node": "elasticache_for_redis", "cluster": "eks",
    "queue": "sqs", "topic": "sns", "stream": "kinesis_data_streams",
    "data_stream": "kinesis_data_streams", "table": "dynamodb",
    "bucket_with_objects": "s3", "cdn": "cloudfront", "distribution": "cloudfront",
    "dns": "route_53", "zone": "route_53", "gateway": "internet_gateway",
    "subnet": "group_subnet", "availability_zone": "group_availability_zone",
    "az": "group_availability_zone", "region": "group_aws_cloud",
}

_AWS4_SHAPE_RE = re.compile(r"shape=mxgraph\.aws4\.([A-Za-z0-9_]+)")
_STYLE_ATTR_RE = re.compile(r'style="([^"]*)"')


def resolve_service(name: str) -> str:
    """Map a model-guessed service name onto a real aws4 stencil name."""
    return _NAME_ALIASES.get(name, name)


def tile_color(service: str) -> str:
    """Brand tile color for a resolved service name."""
    return _TILE_COLORS.get(service, _DEFAULT_TILE)


def canonical_icon_style(service: str) -> str:
    """Full canonical style string for an AWS4 resource-icon vertex."""
    resolved = resolve_service(service)
    return (
        f"sketch=0;points={_POINTS};outlineConnect=0;fontColor=#232F3E;"
        f"fillColor={tile_color(resolved)};strokeColor=#ffffff;dashed=0;"
        f"verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;"
        f"fontSize=14;fontStyle=0;aspect=fixed;"
        f"shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.{resolved};"
        f"rounded=1;"
    )


def upgrade_aws4_style(style: str) -> str:
    """Rewrite one style string: bare aws4 service shape -> canonical form.

    Registered classes (group/productIcon/resourceIcon/...) and non-aws4
    styles pass through untouched. Already-canonical styles are idempotent.
    """
    match = _AWS4_SHAPE_RE.search(style)
    if match is None:
        return style
    name = match.group(1)
    if name in REGISTERED_AWS4_SHAPES:
        return style
    if "resIcon=" in style:
        # Already wrapped (possibly with model-chosen extras); keep as-is.
        return style
    return canonical_icon_style(name)


def upgrade_aws4_xml(xml: str) -> str:
    """Apply :func:`upgrade_aws4_style` to every ``style="..."`` attribute."""
    if "mxgraph.aws4." not in xml:
        return xml
    return _STYLE_ATTR_RE.sub(
        lambda m: 'style="' + upgrade_aws4_style(m.group(1)) + '"', xml
    )


__all__ = [
    "REGISTERED_AWS4_SHAPES",
    "canonical_icon_style",
    "resolve_service",
    "tile_color",
    "upgrade_aws4_style",
    "upgrade_aws4_xml",
]
