# SPDX-License-Identifier: MPL-2.0
"""Bundled OFFLINE DEMO price snapshot (EVOLUTION-PLAN F3.1a).

!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
!!  THESE FIGURES ARE APPROXIMATE PUBLIC LIST PRICES, SHIPPED FOR AIR-GAPPED !!
!!  DEMOS AND LOCAL DEVELOPMENT ONLY. THEY ARE **NOT** A BILLING SOURCE OF   !!
!!  TRUTH. A real ``services.pricing.sync.fetch_and_ingest`` run REPLACES     !!
!!  them, and every screen that renders a seed-derived number MUST show the   !!
!!  seed stamp (``prices_as_of`` + ``source == "seed"``) so nobody mistakes   !!
!!  a rounded-off catalogue price for a negotiated or spot rate.              !!
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!

WHY BUNDLE PRICES AT ALL
------------------------
The platform promises offline-first behaviour: an installation with no egress
must still be able to show a cost panel instead of an empty grid of UNKNOWNs.
Shipping a small, REVIEWED, LABELLED snapshot achieves that without pretending
we have live pricing. The moment a snapshot is ingested from the AWS bulk API
(``source='aws_bulk'``), it supersedes the seed for that service+region because
snapshots are versioned and the newest one wins.

WHAT IS COVERED (and what deliberately is NOT)
----------------------------------------------
Deliberately narrow: only the handful of resources the generator emits by
default, in ``us-east-1``, using the REAL AWS bulk ``serviceCode`` spellings
(``AmazonEC2``, ``AmazonS3``, ``AWSLambda``, ``AmazonEBS``, ``AmazonVPC``) so a
later bulk download merges cleanly instead of living in a parallel universe of
made-up codes. Absent on purpose: RDS/ElastiCache/EKS/SageMaker and every
other expensive, highly-variable service - those stay UNKNOWN (fail closed)
rather than shipping a number somebody might trust.

Provenance markers on EVERY row: ``attributes["_source"] == "seed"`` plus the
snapshot-level ``checksum="seed"`` written by
:func:`services.pricing.sync.ensure_seed_if_empty`.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from services.pricing.parser import build_term

#: Provenance stamp for the bundled snapshot. Displayed as "prices as of".
SEED_PRICES_AS_OF = "2026-12-01"

#: Snapshot-level marker distinguishing bundled rows from downloaded ones.
SEED_CHECKSUM = "seed"

#: Source label stored in ``price_snapshots.source``.
SEED_SOURCE = "seed"

#: Default region for every bundled figure (the generator's home turf).
SEED_REGION = "us-east-1"

#: Units the bundled catalogue is allowed to use. Asserted by the unit tests: a
#: novel unit here would silently become an unpriceable term.
SEED_ALLOWED_UNITS = frozenset({"Hrs", "GB-Month", "GB-Second", "Requests", "GBytes"})

#: Service codes covered by the bundle (real AWS bulk spellings).
SEED_SERVICE_CODES = ("AmazonEC2", "AmazonS3", "AWSLambda", "AmazonEBS", "AmazonVPC")


def _term(
    *,
    service_code: str,
    sku: str,
    usage_type: Optional[str],
    operation: Optional[str],
    unit: str,
    per_unit: str,
    attributes: Optional[Dict[str, Any]] = None,
    region: str = SEED_REGION,
    description: Optional[str] = None,
) -> Dict[str, Any]:
    """One bundled term, tagged as seed data. Rates are Decimal-exact."""
    merged: Dict[str, Any] = {
        "productFamily": (
            "Compute Instance" if service_code == "AmazonEC2" else "Bundle"
        ),
        "_source": "seed",
    }
    merged.update(attributes or {})
    return build_term(
        sku=f"seed-{sku}",
        service_code=service_code,
        region=region,
        usage_type=usage_type,
        operation=operation,
        attributes=merged,
        unit=unit,
        per_unit=Decimal(per_unit),
        currency="USD",
        dimensions={
            "begin_range": "0",
            "end_range": "Inf",
            "description": description or f"Bundled seed list price for {sku}",
            "applies_to": [],
        },
    )


_EC2_LINUX_BASE = {"operatingSystem": "Linux", "tenancy": "Shared"}


def _ec2_kwargs(
    instance_type: str, per_hour: str, memory: str, vcpu: str
) -> Dict[str, Any]:
    """Keyword args for one on-demand EC2 Linux row (DRY over eleven sizes)."""
    return {
        "service_code": "AmazonEC2",
        "sku": f"ec2-ondemand-linux-{instance_type}",
        "usage_type": f"{instance_type}:OnDemand",
        "operation": "RunInstances",
        "unit": "Hrs",
        "per_unit": per_hour,
        "attributes": {
            **_EC2_LINUX_BASE,
            "instanceType": instance_type,
            "memory": memory,
            "vcpu": vcpu,
            "capacitystatus": "Use:On-Demand",
        },
        "description": f"Amazon EC2 On-Demand {instance_type} (Linux/UNIX), us-east-1",
    }


#: The whole bundled catalogue as declarative keyword bags. Data, not logic:
#: reviewing/cherry-picking a price means editing a number here, nowhere else.
_ROW_SPECS: Tuple[Dict[str, Any], ...] = (
    # ---- Compute: EC2 on-demand Linux, us-east-1 ---------------------------
    _ec2_kwargs("t3.nano", "0.0042", "0.5 GiB", "2"),
    _ec2_kwargs("t3.micro", "0.0104", "1 GiB", "2"),
    _ec2_kwargs("t3.small", "0.0208", "2 GiB", "2"),
    _ec2_kwargs("t3.medium", "0.0416", "4 GiB", "2"),
    _ec2_kwargs("t3.large", "0.0832", "8 GiB", "2"),
    _ec2_kwargs("m5.large", "0.096", "8 GiB", "2"),
    _ec2_kwargs("m5.xlarge", "0.192", "16 GiB", "4"),
    _ec2_kwargs("m5.2xlarge", "0.384", "32 GiB", "8"),
    _ec2_kwargs("c5.large", "0.085", "4 GiB", "2"),
    _ec2_kwargs("c5.xlarge", "0.17", "8 GiB", "4"),
    _ec2_kwargs("r5.large", "0.126", "16 GiB", "2"),
    # Windows carries the well-known platform premium; bundled so plans that
    # forget to declare an OS still land somewhere sane.
    {
        "service_code": "AmazonEC2",
        "sku": "ec2-ondemand-windows-t3.micro",
        "usage_type": "t3.micro:OnDemand:Windows",
        "operation": "RunInstances",
        "unit": "Hrs",
        "per_unit": "0.0156",
        "attributes": {
            "operatingSystem": "Windows",
            "tenancy": "Shared",
            "instanceType": "t3.micro",
            "memory": "1 GiB",
            "vcpu": "2",
        },
        "description": "Amazon EC2 On-Demand t3.micro (Windows), us-east-1",
    },
    # ---- Object storage: S3 ------------------------------------------------
    {
        "service_code": "AmazonS3",
        "sku": "s3-standard-storage",
        "usage_type": "TimedStorage-ByteHrs",
        "operation": "CreateBucket",
        "unit": "GB-Month",
        "per_unit": "0.023",
        "attributes": {"storageClass": "Standard", "productFamily": "Storage Storage"},
        "description": "Amazon S3 Standard storage, first 50 TB / month",
    },
    {
        "service_code": "AmazonS3",
        "sku": "s3-standard-ia-storage",
        "usage_type": "TimedStorage-ByteHrs",
        "operation": "CreateBucket",
        "unit": "GB-Month",
        "per_unit": "0.0125",
        "attributes": {
            "storageClass": "Standard_IA",
            "productFamily": "Storage Storage",
        },
        "description": "Amazon S3 Standard-IA storage",
    },
    {
        "service_code": "AmazonS3",
        "sku": "s3-put-requests",
        "usage_type": "PutRequests-Tier1",
        "operation": "PutObject",
        "unit": "Requests",
        "per_unit": "0.000005",
        "attributes": {"productFamily": "Requests"},
        "description": "Amazon S3 PUT/LIST requests ($0.005 per 1,000)",
    },
    {
        "service_code": "AmazonS3",
        "sku": "s3-get-requests",
        "usage_type": "GetRequests-Tier2",
        "operation": "GetObject",
        "unit": "Requests",
        "per_unit": "0.0000004",
        "attributes": {"productFamily": "Requests"},
        "description": "Amazon S3 GET requests ($0.40 per 1,000,000)",
    },
    # ---- Serverless: Lambda ------------------------------------------------
    {
        "service_code": "AWSLambda",
        "sku": "lambda-duration-gb-second",
        "usage_type": "Duration",
        "operation": "Run",
        "unit": "GB-Second",
        "per_unit": "0.00001667",
        "attributes": {"productFamily": "Compute", "operatingSystem": "Linux"},
        "description": "AWS Lambda consumed duration beyond the free tier",
    },
    {
        "service_code": "AWSLambda",
        "sku": "lambda-requests",
        "usage_type": "Requests",
        "operation": "Run",
        "unit": "Requests",
        "per_unit": "0.0000002",
        "attributes": {"productFamily": "Compute"},
        "description": "AWS Lambda invocation requests ($0.20 per 1,000,000)",
    },
    # ---- Block storage: EBS ------------------------------------------------
    {
        "service_code": "AmazonEBS",
        "sku": "ebs-gp3-volume",
        "usage_type": "VolumeUsage(gp3)",
        "operation": "CreateVolume",
        "unit": "GB-Month",
        "per_unit": "0.08",
        "attributes": {"volumeType": "gp3", "productFamily": "Storage"},
        "description": "Amazon EBS gp3 general-purpose SSD volume storage",
    },
    {
        "service_code": "AmazonEBS",
        "sku": "ebs-gp2-volume",
        "usage_type": "VolumeUsage(gp2)",
        "operation": "CreateVolume",
        "unit": "GB-Month",
        "per_unit": "0.10",
        "attributes": {"volumeType": "gp2", "productFamily": "Storage"},
        "description": "Amazon EBS gp2 previous-generation SSD volume storage",
    },
    {
        "service_code": "AmazonEBS",
        "sku": "ebs-snapshot-storage",
        "usage_type": "SnapShotUsage",
        "operation": "CreateSnapshot",
        "unit": "GB-Month",
        "per_unit": "0.05",
        "attributes": {"productFamily": "Storage Snapshot"},
        "description": "Amazon EBS snapshot storage",
    },
    # ---- Networking: VPC / Elastic IPs / NAT -------------------------------
    {
        "service_code": "AmazonVPC",
        "sku": "vpc-datatransfer-out",
        "usage_type": "DataTransfer-Out-Bytes",
        "operation": "DataTransferOut",
        "unit": "GBytes",
        "per_unit": "0.09",
        "attributes": {"transferDirection": "Out", "productFamily": "Data Transfer"},
        "description": (
            "Data transferred OUT to the Internet from us-east-1 "
            "(first 100 GB/month free, then $0.09 per GB)"
        ),
    },
    {
        "service_code": "AmazonVPC",
        "sku": "vpc-nat-gateway-hourly",
        "usage_type": "NatGateway:Hrs",
        "operation": "CreateNatGateway",
        "unit": "Hrs",
        "per_unit": "0.045",
        "attributes": {"productFamily": "Network Infrastructure"},
        "description": "NAT Gateway hourly charge (processing billed separately)",
    },
    {
        "service_code": "AmazonVPC",
        "sku": "vpc-public-ipv4-hourly",
        "usage_type": "PublicIPv4:Hrs",
        "operation": "AllocateAddress",
        "unit": "Hrs",
        "per_unit": "0.005",
        "attributes": {"productFamily": "Network Infrastructure"},
        "description": "Public IPv4 address hourly charge (Feb-2024 onwards)",
    },
    {
        "service_code": "AmazonVPC",
        "sku": "vpc-interface-endpoint-hourly",
        "usage_type": "InterfaceEndpoint:Hrs",
        "operation": "CreateVpcEndpoint",
        "unit": "Hrs",
        "per_unit": "0.01",
        "attributes": {"productFamily": "Network Infrastructure"},
        "description": "PrivateLink interface VPC endpoint hourly charge",
    },
)


def seed_terms() -> List[Dict[str, Any]]:
    """The bundled offline price catalogue, freshly rebuilt on every call.

    Returns:
        Normalised terms (identical shape to the bulk-API parsers). Building a
        new list each call keeps callers from accidentally sharing mutable
        ``attributes`` dicts between estimates.
    """
    rows = [_term(**spec) for spec in _ROW_SPECS]
    for term in rows:
        unit = (term.get("rate") or {}).get("unit")
        if unit not in SEED_ALLOWED_UNITS:
            # Bundling a unit the resolver cannot scale would silently produce
            # UNKNOWN rows, so refuse to ship it.
            raise ValueError(f"bundled seed term uses unknown rate unit {unit!r}")
    return rows
