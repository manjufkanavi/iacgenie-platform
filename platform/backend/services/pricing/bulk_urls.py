# SPDX-License-Identifier: MPL-2.0
"""URL builders for the AWS Price List **Bulk API** (EVOLUTION-PLAN F3.1a).

Pure functions, ZERO I/O. Deliberately trivial so the two things that make bulk
downloads painful stay testable:

1. The URLs are boringly stable but easy to typo (``/offers/v1.0/aws/<CODE>/current/...``),
   and a wrong code returns an HTML 404 that used to blow up every downstream
   parser. Building them here means one place to fix.
2. Air-gapped installations need to know WHICH urls a connected box must fetch
   and ship inward. Listing them as pure functions lets an operator enumerate
   the exact download set without executing a single request.

``service_code`` must use the REAL AWS bulk spelling (``AmazonEC2``,
``AmazonS3``, ``AWSLambda``, ...), not the Terraform/provider shorthand.
See :func:`services.pricing.resolver.canonical_service_code` for the tolerant
mapping applied on the lookup side.
"""

from __future__ import annotations

#: Root of the public bulk API. Fixed endpoint - there is no per-account variant.
BULK_ROOT = "https://pricing.us-east-1.amazonaws.com"

#: Master catalogue of every offer file AWS publishes. This is the file a future
#: "discover all services" sync walks; F3.1a only consumes specific offers.
INDEX_URL = f"{BULK_ROOT}/offers/v1.0/aws/index.json"

#: Accepted serialisations for a regional offer file. ``Json`` nests products and
#: terms; ``Csv`` flattens them behind a ``#``-prefixed comment preamble.
FORMATS: tuple[str, ...] = ("Json", "Csv")


def service_offers_url(service_code: str) -> str:
    """Regional index listing every region file for one service offer."""
    return f"{BULK_ROOT}/offers/v1.0/aws/{service_code}/current/index.json"


def region_file_url(service_code: str, region: str, fmt: str = "Json") -> str:
    """Concrete price file for one service+region.

    Args:
        service_code: Real AWS bulk service code, e.g. ``AmazonEC2``.
        region: AWS region slug, e.g. ``us-east-1``.
        fmt: ``Json`` (nested) or ``Csv`` (flat); anything else falls back to
            ``Json`` rather than producing an un-fetchable URL.
    """
    normalised_fmt = fmt if fmt in FORMATS else "Json"
    return (
        f"{BULK_ROOT}/offers/v1.0/aws/{service_code}/current/"
        f"{region}/index.{normalised_fmt}"
    )
