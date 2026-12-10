# SPDX-License-Identifier: MPL-2.0
"""Shared value objects for the cloud seams (EVOLUTION-PLAN F5.1 / F5.2).

Every verb of the ``CloudAdapter`` protocol speaks in these types, so a future
GCP/Azure adapter plugs in without changing routers, services or the API
contract.

DELIBERATELY DEPENDENCY-FREE (stdlib dataclasses, not pydantic): this leaf
package is imported by routers, Celery tasks AND the pure-unit test suite
(``tests/unit/test_cloud_seams.py``). Pulling FastAPI/pydantic/boto3 into it
would make those imports heavy and turn a millisecond unit test into an
integration-shaped one. Vendor SDKs stay lazy, inside the adapter methods that
actually talk to a cloud.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class CloudName(str, Enum):
    """The cloud dimension carried by ``projects.cloud`` (F5.1).

    Subclasses ``str`` so members serialise straight into JSON/API payloads and
    compare equal to the slugs stored in Postgres.
    """

    AWS = "aws"
    GCP = "gcp"
    AZURE = "azure"


class PriceStatus(str, Enum):
    """Fail-closed pricing verdict attached to every :class:`PriceQuote`.

    ``KNOWN`` means a real number came from the pricing source;
    ``UNKNOWN_PRICE`` means "we do not know" — callers must render UNKNOWN,
    never $0. A silent zero is indistinguishable from free and has burned
    budgets before (EVOLUTION-PLAN F3.2).
    """

    KNOWN = "known"
    UNKNOWN_PRICE = "unknown_price"


@dataclass
class ResourceRef:
    """Minimal pointer at one piece of infrastructure, cloud-neutral.

    Attributes:
        cloud_id: Vendor identifier (ARN, resource id, fully qualified name).
        resource_type: Normalised type slug, e.g. ``aws_instance``.
        region: Region/account locality the resource lives in.
        tags: Free-form vendor labels/tags/labels dictionary.
    """

    cloud_id: str
    resource_type: str
    region: str
    tags: dict = field(default_factory=dict)


@dataclass
class PriceQuote:
    """Monthly cost answer for one resource specification.

    Attributes:
        monthly_usd: Estimated monthly USD spend, or ``None`` when unknown.
        price_status: Whether ``monthly_usd`` is trustworthy.
        prices_as_of: ISO timestamp/stamp of the underlying price snapshot.
        service_code: Vendor service bucket the lookup targeted (e.g. ``ec2``).
        note: Human-readable explanation, especially for UNKNOWN quotes.
    """

    monthly_usd: Optional[float]
    price_status: PriceStatus
    prices_as_of: Optional[str] = None
    service_code: Optional[str] = None
    note: Optional[str] = None

    @classmethod
    def unknown(cls, service_code: Optional[str] = None, note: Optional[str] = None):
        """Build the fail-closed quote: NO price, explicitly flagged unknown.

        Used wherever a real resolver is not wired yet. Never fabricates 0.0.
        """
        return cls(
            monthly_usd=None,
            price_status=PriceStatus.UNKNOWN_PRICE,
            service_code=service_code,
            note=note,
        )


@dataclass
class DriftDelta:
    """One difference between declared intent and observed reality (F2.4).

    Attributes:
        resource: The drifted resource.
        attribute: Attribute name that disagrees.
        declared: Value asserted by our generated code/state.
        recorded: Value observed in the cloud.
    """

    resource: ResourceRef
    attribute: str
    declared: Any
    recorded: Any


@dataclass
class CredentialsResult:
    """Outcome of resolving cloud credentials for a project (F5.4).

    Attributes:
        ok: True once usable credentials were handed back.
        kind: Credential kind that satisfied the request.
        error: Failure reason when ``ok`` is False.
        resolved_at: ISO timestamp of the resolution.
    """

    ok: bool
    kind: Optional[str] = None
    error: Optional[str] = None
    resolved_at: Optional[str] = None


class CloudFeatureNotImplemented(RuntimeError):
    """Raised when a seam is reachable but the work lands in a later wave.

    Keeps roadmap gaps LOUD instead of silent: routers surface the feature ref
    (F5.x / F6.x) in the API response rather than pretending support exists.

    Attributes:
        feature_ref: Evolution-plan item that owns the missing behaviour.
        message: Operator-facing explanation of what is missing.
    """

    def __init__(self, feature_ref: str, message: str) -> None:
        super().__init__(f"[{feature_ref}] {message}")
        self.feature_ref = feature_ref
        self.message = message
