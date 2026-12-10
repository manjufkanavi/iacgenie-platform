# SPDX-License-Identifier: MPL-2.0
"""Single source of truth for the cloud dimension (EVOLUTION-PLAN F5.1).

Routers, validators and the ``GET /api/clouds`` discovery endpoint all read the
constants HERE instead of repeating literals, so the API, the Postgres CHECK
constraints (migration 013) and the adapters can never drift apart.
"""

import logging

from services.cloud_adapters.aws import AwsCloudAdapter
from services.cloud_adapters.gcp import GcpCloudAdapter
from services.cloud_adapters.protocol import CloudAdapter
from services.cloud_adapters.types import CloudFeatureNotImplemented, CloudName

logger = logging.getLogger(__name__)


#: Credential kinds accepted by ``cloud_credentials.kind`` (mirrored by the
#: ``cloud_credentials_kindAllowed`` CHECK constraint in migration 013).
#: OpenBao stores credential KINDS, not just blobs — AWS assumes roles, GCP
#: federates via WIF/service-account keys, Azure via Entra (F5.4).
SUPPORTED_CREDENTIAL_KINDS: frozenset[str] = frozenset(
    {
        "aws_assume_role",
        "aws_access_key",
        "gcp_sa_key",
        "gcp_wif",
        "azure_entra_fed",
        "azure_sp_secret",
    }
)

#: Kind assigned when a caller omits it — AWS-first, matching projects.cloud.
DEFAULT_CREDENTIAL_KIND: str = "aws_access_key"

#: Clouds the platform understands structurally, even where the adapter is a
#: roadmap stub (Azure is still one; GCP went GA in P5.1).
SUPPORTED_CLOUDS: tuple[CloudName, ...] = (
    CloudName.AWS,
    CloudName.GCP,
    CloudName.AZURE,
)

#: Every new project lands here until the operator picks otherwise.
DEFAULT_CLOUD: CloudName = CloudName.AWS


def get_cloud_adapter(cloud: str) -> CloudAdapter:
    """Return the adapter for a cloud slug (case-insensitive).

    Args:
        cloud: Cloud slug, e.g. ``"aws"`` / ``"AWS"``.

    Returns:
        The concrete adapter instance for that cloud.

    Raises:
        ValueError: Unknown slug — the message lists the supported clouds so the
            caller can self-correct without reading docs.
        CloudFeatureNotImplemented: Known cloud whose adapter is still a roadmap
            item (Azure; GCP landed in P5.1).
    """
    slug = (cloud or "").strip().lower()

    if slug == CloudName.AWS.value:
        return AwsCloudAdapter()

    if slug == CloudName.GCP.value:
        # Unbound on purpose: the GCP project is deployment data, supplied by
        # the caller (or GOOGLE_CLOUD_PROJECT) rather than baked into a
        # process-wide singleton. Verbs that need it raise loudly.
        return GcpCloudAdapter()

    if slug == CloudName.AZURE.value:
        raise CloudFeatureNotImplemented(
            "F5.6",
            "Azure adapter is post-GCP roadmap work; GCP went GA in P5.1. "
            f"Requested cloud: {slug}.",
        )

    supported = ", ".join(c.value for c in SUPPORTED_CLOUDS)
    raise ValueError(f"Unsupported cloud '{cloud}'. Supported clouds: {supported}.")


def adapter_capabilities() -> dict[str, dict]:
    """Capability advertisement per cloud, consumed by ``GET /api/clouds``.

    Unsupported clouds are reported with ``available=False`` plus the owning
    feature ref, so the UI can grey out a cloud instead of discovering the gap
    on a 500.
    """
    advertisements: dict[str, dict] = {}
    for cloud in SUPPORTED_CLOUDS:
        try:
            adapter = get_cloud_adapter(cloud.value)
        except CloudFeatureNotImplemented as exc:
            advertisements[cloud.value] = {
                "available": False,
                "capabilities": {},
                "feature_ref": exc.feature_ref,
                "reason": exc.message,
            }
            continue
        advertisements[cloud.value] = {
            "available": True,
            "capabilities": adapter.capabilities(),
            "feature_ref": None,
            "reason": None,
        }
    return advertisements
