# SPDX-License-Identifier: MPL-2.0
"""The ``CloudAdapter`` contract (EVOLUTION-PLAN F5.2).

HashiCorp's own guidance is that Terraform deliberately does NOT abstract
vendors; the multi-cloud story comes from composition. This protocol is that
lightweight abstraction: five verbs (credentials / inventory / pricing / drift
/ regions) that routers and services call, with one implementation per cloud.
Adding GCP or Azure means shipping a new class — never editing a router.

Declared as a ``runtime_checkable`` Protocol so tests can assert conformance
(``isinstance(adapter, CloudAdapter)``) without inheritance gymnastics.
"""

from typing import Protocol, runtime_checkable

from services.cloud_adapters.types import (
    CloudName,
    CredentialsResult,
    DriftDelta,
    PriceQuote,
    ResourceRef,
)


@runtime_checkable
class CloudAdapter(Protocol):
    """Vendor-neutral surface every cloud adapter must provide."""

    def cloud_name(self) -> CloudName:
        """Which cloud this adapter talks to (slug used in ``projects.cloud``)."""
        ...

    def capabilities(self) -> dict[str, bool]:
        """Advertise which verbs are actually implemented for this cloud.

        Callers MUST consult this before invoking a verb: unimplemented verbs
        raise :class:`~services.cloud_adapters.types.CloudFeatureNotImplemented`
        rather than degrading quietly.
        """
        ...

    def credentials_resolve(self, project_id: str) -> CredentialsResult:
        """Resolve scoped credentials for a project (OpenBao-backed, F5.4)."""
        ...

    def inventory_list(self, region: str) -> list[ResourceRef]:
        """List existing resources in a region (brownfield import, F6.1)."""
        ...

    def pricing_lookup(self, resource_spec: dict) -> PriceQuote:
        """Return a monthly price estimate; UNKNOWN when not resolvable."""
        ...

    def drift_query(self, resources: list[ResourceRef]) -> list[DriftDelta]:
        """Compare declared state against observed state (F2.4)."""
        ...

    def regions_list(self) -> list[str]:
        """Regions this cloud offers for the account/org in question."""
        ...
