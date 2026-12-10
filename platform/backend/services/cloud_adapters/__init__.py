# SPDX-License-Identifier: MPL-2.0
"""Cloud seams: one vendor-neutral contract, one adapter per cloud (F5.1/F5.2).

Import surface kept tiny and dependency-free — callers reach for
:data:`~services.cloud_adapters.registry.SUPPORTED_CLOUDS`,
:func:`~services.cloud_adapters.registry.get_cloud_adapter` and the value
objects in :mod:`services.cloud_adapters.types`.
"""

from services.cloud_adapters.registry import (
    DEFAULT_CLOUD,
    DEFAULT_CREDENTIAL_KIND,
    SUPPORTED_CLOUDS,
    SUPPORTED_CREDENTIAL_KINDS,
    adapter_capabilities,
    get_cloud_adapter,
)
from services.cloud_adapters.types import (
    CloudFeatureNotImplemented,
    CloudName,
    CredentialsResult,
    DriftDelta,
    PriceQuote,
    PriceStatus,
    ResourceRef,
)

__all__ = [
    "DEFAULT_CLOUD",
    "DEFAULT_CREDENTIAL_KIND",
    "SUPPORTED_CLOUDS",
    "SUPPORTED_CREDENTIAL_KINDS",
    "CloudFeatureNotImplemented",
    "CloudName",
    "CredentialsResult",
    "DriftDelta",
    "PriceQuote",
    "PriceStatus",
    "ResourceRef",
    "adapter_capabilities",
    "get_cloud_adapter",
]
