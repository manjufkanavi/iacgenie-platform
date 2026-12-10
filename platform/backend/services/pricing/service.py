# SPDX-License-Identifier: MPL-2.0
"""Estimation façade: specs (or a tofu plan) in, an honest cost document out (F3.1a).

This is the module the REST router and the Celery beat will call in F3.1b; it is
defined now so the seam exists before the UI does. Two entry points:

* :func:`estimate_from_specs` - explicit resource specifications.
* :func:`plan_json_estimate`  - a ``tofu show -json`` plan document, translated
  resource-by-resource into specs.

WHAT THE OUTPUT PROMISES
------------------------
``total_monthly_usd`` sums ONLY the lines whose ``price_status`` is ``known``.
Unknown lines contribute NOTHING to the total but are counted in
``coverage.unknown`` and travel back with ``price_status="unknown_price"``. That
is the fail-closed contract in concrete form: an estimate for a stack containing
an unmappable resource is visibly INCOMPLETE, never confidently wrong. A caller
that wants a single number must look at coverage before believing the total.

``prices_as_of`` propagates the snapshot stamp (the bundled catalogue reports
``2026-12-01``), so a UI can render "prices as of <stamp>, source <seed|aws_bulk>"
next to every figure - mandatory for seed data.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from services.cloud_adapters.types import PriceStatus
from services.pricing.resolver import PriceResolver, quantise_money
from services.pricing.sync import allow_sync_or_async, load_terms

logger = logging.getLogger(__name__)


#: Terraform/OpenTofu actions that consume money. ``delete`` frees capacity
#: (netting it out is a different, harder conversation), ``no-op`` changes
#: nothing and ``read`` is a data source - none of them belong in a monthly
#: estimate, so they are reported as SKIPPED rather than silently zeroed.
BILLABLE_ACTIONS = frozenset({"create", "update", "replace"})


def _tf_after(change: Dict[str, Any]) -> Dict[str, Any]:
    after = (change or {}).get("after")
    return after if isinstance(after, dict) else {}


def _terraform_mapping(
    resource_type: str, after: Dict[str, Any], region: str
) -> Dict[str, Any]:
    """Translate one OpenTofu resource into a pricing spec.

    Explicit mappings only. Anything unlisted comes back as a bare service-less
    spec carrying an explanatory note, which the resolver turns into an UNKNOWN
    quote - the honest answer for a resource we cannot price yet.
    """

    def spec(service: str, **extra: Any) -> Dict[str, Any]:
        merged = {"service": service, "region": after.get("region") or region}
        merged.update({k: v for k, v in extra.items() if v is not None})
        return merged

    if resource_type == "aws_instance":
        return spec("AmazonEC2", instance_type=after.get("instance_type"))
    if resource_type == "aws_ebs_volume":
        return spec(
            "AmazonEBS",
            volume_type=after.get("type") or "gp3",
            storage_gb=after.get("size"),
        )
    if resource_type == "aws_s3_bucket":
        # Buckets do not declare a storage class in HCL (lifecycle rules do), so
        # the estimate leans on the documented default GB-months assumption.
        return spec("AmazonS3")
    if resource_type == "aws_lambda_function":
        return spec("AWSLambda")
    if resource_type == "aws_db_instance":
        # Mapped deliberately, but the bundle carries no RDS prices: the quote
        # stays UNKNOWN instead of borrowing an EC2 number.
        return spec("AmazonRDS", instance_type=after.get("instance_class"))
    if resource_type in ("aws_lb", "aws_alb", "aws_elb"):
        return spec("AwsElasticLoadBalancing")
    if resource_type == "aws_nat_gateway":
        return spec("AmazonVPC", usage_type="NatGateway:Hrs")
    if resource_type == "aws_eip":
        return spec("AmazonVPC", usage_type="PublicIPv4:Hrs")
    if resource_type == "aws_route53_zone":
        return spec("AmazonRoute53")
    if resource_type == "aws_cloudfront_distribution":
        return spec("AmazonCloudFront")
    if resource_type == "aws_ecs_service":
        return spec("AmazonECS")
    if resource_type == "aws_eks_cluster":
        return spec("AmazonEKS")
    if resource_type == "aws_dynamodb_table":
        return spec("AmazonDynamoDB")

    return {
        "service": None,
        "region": after.get("region") or region,
        "note": f"no pricing mapping for resource type {resource_type} yet",
    }


def _render(
    resolver: PriceResolver,
    entries: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    provenance: Dict[str, Any],
) -> Dict[str, Any]:
    """Price a list of ``(meta, spec)`` pairs into the estimate document."""
    breakdown: List[Dict[str, Any]] = []
    total = Decimal("0")
    priced = 0
    unknown = 0

    for meta, spec in entries:
        quote = resolver.lookup(spec)
        rendered = quote.to_dict()
        entry: Dict[str, Any] = {"spec": spec, "quote": rendered}
        entry.update(meta)
        breakdown.append(entry)

        if quote.price_status == PriceStatus.KNOWN and quote.monthly_usd is not None:
            total += quote.monthly_usd
            priced += 1
        else:
            # Fail-closed accounting: invisible in the total, loud in coverage.
            unknown += 1

    return {
        "breakdown": breakdown,
        "total_monthly_usd": str(quantise_money(total)),
        "coverage": {"priced": priced, "unknown": unknown},
        "prices_as_of": provenance.get("prices_as_of"),
        "source": provenance.get("source"),
        "snapshot_id": provenance.get("snapshot_id"),
        "resolver_coverage": resolver.coverage(),
    }


@allow_sync_or_async
async def estimate_from_specs(
    specs: List[Dict[str, Any]],
    region: str = "us-east-1",
    assumptions: Optional[Dict[str, Any]] = None,
    adapter: Any = None,
) -> Dict[str, Any]:
    """Estimate a list of resource specs against the freshest price snapshot.

    Args:
        specs: Resource specifications (see :meth:`PriceResolver.lookup`).
        region: Default region for specs that omit one.
        assumptions: Usage-profile overrides layered over the documented defaults.
        adapter: DB adapter, or ``None`` to price from the bundled catalogue.

    Returns:
        Estimate document: ``breakdown``, ``total_monthly_usd`` (string, KNOWN
        lines only), ``coverage`` counters, ``prices_as_of`` and provenance.
    """
    specs = specs or []
    loaded = await load_terms(adapter, region=region)
    resolver = PriceResolver(
        loaded.get("terms") or [],
        assumptions=assumptions,
        prices_as_of=loaded.get("prices_as_of"),
    )
    entries = [
        ({}, spec if isinstance(spec, dict) else {"service": None}) for spec in specs
    ]
    return _render(resolver, entries, loaded)


@allow_sync_or_async
async def plan_json_estimate(
    plan_json: Dict[str, Any],
    region: str = "us-east-1",
    assumptions: Optional[Dict[str, Any]] = None,
    adapter: Any = None,
) -> Dict[str, Any]:
    """Estimate the monthly cost of a ``tofu show -json`` plan document.

    Walks ``resource_changes[]`` and prices every billable change through the
    explicit Terraform mapping table. Unmapped types and unmapped services stay
    UNKNOWN, and non-billable actions (destroy/read/no-op) are listed under
    ``skipped`` with a reason instead of polluting the total.

    Args:
        plan_json: Parsed plan document (``format_version`` + ``resource_changes``).
        region: Default region when a resource declares none.
        assumptions: Usage-profile overrides.
        adapter: DB adapter, or ``None`` for the bundled catalogue.

    Returns:
        Estimate document as :func:`estimate_from_specs`, extended with
        ``plan_format`` and ``skipped``.
    """
    plan_json = plan_json if isinstance(plan_json, dict) else {}
    changes = plan_json.get("resource_changes")
    changes = changes if isinstance(changes, list) else []

    loaded = await load_terms(adapter, region=region)
    resolver = PriceResolver(
        loaded.get("terms") or [],
        assumptions=assumptions,
        prices_as_of=loaded.get("prices_as_of"),
    )

    entries: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    skipped: List[Dict[str, Any]] = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        address = change.get("address") or change.get("name") or "<anonymous>"
        resource_type = str(change.get("type") or "<unknown>")
        delta = change.get("change") if isinstance(change.get("change"), dict) else {}
        actions = delta.get("actions") if isinstance(delta.get("actions"), list) else []
        action_set = {str(action) for action in actions}

        if not (action_set & BILLABLE_ACTIONS):
            skipped.append(
                {
                    "address": address,
                    "resource_type": resource_type,
                    "actions": sorted(action_set),
                    "reason": "not a billable action (destroy/read/no-op are not estimated)",
                }
            )
            continue

        spec = _terraform_mapping(resource_type, _tf_after(delta), region)
        meta = {
            "address": address,
            "resource_type": resource_type,
            "actions": sorted(action_set),
        }
        if spec.get("note"):
            meta["note"] = spec.pop("note")
        entries.append((meta, spec))

    estimate = _render(resolver, entries, loaded)
    estimate["plan_format"] = plan_json.get("format_version")
    estimate["skipped"] = skipped
    return estimate
