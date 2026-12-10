# SPDX-License-Identifier: MPL-2.0
"""AWS implementation of the :class:`CloudAdapter` seam (EVOLUTION-PLAN F5.2).

Depth-first sequencing per the evolution plan: AWS first, GCP/Azure slot in
later behind the identical protocol. Everything here is intentionally narrow —
this file owns the AWS vocabulary, nothing else.

RULE: boto3 is imported LAZILY, inside the methods that need it. Importing this
module must never pull the AWS SDK (cold-start latency, and unit tests run
without boto3 installed). See :func:`_boto3` for the single sanctioned import
site.

Pricing FAILS CLOSED: until the F3.1 pricing resolver lands, every lookup
returns ``PriceQuote.unknown(...)`` — never ``0.0``, because a fabricated zero
is indistinguishable from "free" and silently corrupts budget gates.
"""

import logging
from typing import Any

from services.cloud_adapters.types import (
    CloudFeatureNotImplemented,
    CloudName,
    CredentialsResult,
    DriftDelta,
    PriceQuote,
    ResourceRef,
)

logger = logging.getLogger(__name__)


#: Curated list of major AWS regions offered to the UI. Static on purpose: the
#: authoritative account-specific list arrives with the EC2 describe-regions
#: call in F6.1, and hardcoding avoids an API round-trip per page load.
AWS_REGIONS: tuple[str, ...] = (
    "us-east-1",
    "us-east-2",
    "us-west-1",
    "us-west-2",
    "eu-west-1",
    "eu-central-1",
    "ap-south-1",
    "ap-southeast-1",
    "ap-northeast-1",
    "sa-east-1",
    "ca-central-1",
    "af-south-1",
)


def _boto3() -> Any:
    """Lazy boto3 accessor — the ONLY place the AWS SDK is imported.

    Kept private and uncalled until a verb actually needs the SDK; the point is
    that ``import services.cloud_adapters.aws`` stays free of third-party
    dependencies forever.
    """
    import boto3  # noqa: PLC0415 - deliberate lazy vendor import

    return boto3


class AwsCloudAdapter:
    """Concrete :class:`~services.cloud_adapters.protocol.CloudAdapter` for AWS."""

    def cloud_name(self) -> CloudName:
        """Report the cloud slug this adapter implements."""
        return CloudName.AWS

    def capabilities(self) -> dict[str, bool]:
        """Verb support matrix surfaced by ``GET /api/clouds``.

        ``credentials``/``pricing``/``regions`` are the verbs this adapter owns
        (credential RESOLUTION still waits on the F5.4 OpenBao wiring and raises
        loudly until then); ``inventory``/``drift`` stay False until F6.1 / F2.4
        land. Advertising the gap truthfully is what stops callers from assuming
        coverage that does not exist.
        """
        return {
            "credentials": True,
            "pricing": True,
            "inventory": False,
            "drift": False,
            "regions": True,
        }

    def credentials_resolve(self, project_id: str) -> CredentialsResult:
        """Placeholder until F5.4 wires credential resolution.

        Raises:
            CloudFeatureNotImplemented: always, until the cloud_credentials /
                OpenBao path is connected.
        """
        raise CloudFeatureNotImplemented(
            "F5.4",
            "credential resolution wires into the cloud_credentials/OpenBao path "
            "(per-org/project/cloud KV paths + credential kinds); not enabled yet.",
        )

    def inventory_list(self, region: str) -> list[ResourceRef]:
        """Brownfield import lands with F6.1."""
        raise CloudFeatureNotImplemented(
            "F6.1",
            "resource inventory ships with F6.1 (brownfield import); "
            f"inventory_list(region={region!r}) is not wired to boto3 yet.",
        )

    def pricing_lookup(self, resource_spec: dict) -> PriceQuote:
        """Fail closed: no pricing resolver yet, therefore no number.

        Args:
            resource_spec: Vendor-neutral spec (``service``, instance type, ...).

        Returns:
            A ``PriceQuote`` whose ``price_status`` is ``UNKNOWN_PRICE`` and
            whose ``monthly_usd`` is ``None``. NEVER ``0.0``.
        """
        service = resource_spec.get("service")
        logger.debug("AWS pricing unresolved (fail-closed): service=%r", service)
        return PriceQuote.unknown(
            service_code=service,
            note="pricing resolver lands with F3.1",
        )

    def drift_query(self, resources: list[ResourceRef]) -> list[DriftDelta]:
        """Live-state drift detection lands with F2.4."""
        raise CloudFeatureNotImplemented(
            "F2.4",
            "drift querying needs the live-state reader from F2.4; "
            "no AWS Describe* calls are made yet.",
        )

    def regions_list(self) -> list[str]:
        """Curated static AWS region list (see :data:`AWS_REGIONS`)."""
        return list(AWS_REGIONS)
