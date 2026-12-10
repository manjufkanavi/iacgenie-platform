# SPDX-License-Identifier: MPL-2.0
"""GCP implementation of the :class:`CloudAdapter` seam (EVOLUTION-PLAN P5.1 / F5.6).

The seam docstring in :mod:`services.cloud_adapters.protocol` states the mandate
plainly: *"Adding GCP or Azure means shipping a new class - never editing a
router."* This file is that class. ``routers/clouds.py``, the credential router
and the pricing routes discover GCP through
:func:`services.cloud_adapters.registry.get_cloud_adapter` and
:meth:`GcpCloudAdapter.capabilities`; none of them know this module exists.

WHY PLAIN REST OVER HTTPX (NOT ``googleapiclient``)
--------------------------------------------------
The repo's HTTP habit is ``httpx`` (``services/drift/notifier.py``,
``services/smtp2go_email_service.py``, ``modules/secret_store/vault_client.py``
and friends all use it), and the three endpoints below are boring authenticated
GETs. ``google-api-python-client`` is NOT a declared requirement of this backend
(it rides in transitively behind ``google-generativeai``), so building on it
would put a phantom dependency between the platform and GCP. Discovery documents,
batching and retry wrappers buy nothing for four URLs. ``google-auth`` IS used -
but lazily, and only to mint an OAuth2 bearer token, which is exactly the job it
does well (see :func:`default_token_supplier`).

INVENTORY + DRIFT: CLOUD ASSET INVENTORY, AND WHY
-------------------------------------------------
Chosen: **Cloud Asset Inventory** (``cloudasset.googleapis.com/v1``).
Rejected alternative: fanning out over Compute zonal APIs (``instances.list`` per
zone, ``disks.list`` per zone, ...) plus a separate call per storage/database
service.

* Coverage per call: one paged CAI listing spans compute, storage, Kubernetes,
  SQL, Run and dozens more asset types; the zonal route needs a bespoke client
  per service and a zone enumeration first, i.e. N*M round trips that grow with
  every service we care about.
* Labels/tags arrive on the asset, which is what drift comparison needs.
* Cost of the choice, stated honestly: CAI is EVENTUALLY CONSISTENT (changes can
  lag by minutes) and must be ENABLED on the project. A drift scan therefore
  reports what CAI knew, not necessarily what the API knew a moment ago. That is
  the correct trade for brownfield inventory and scheduled drift sweeps, and it
  is why :meth:`GcpCloudAdapter.zones_list` exists for callers that need the
  authoritative, strongly-consistent Compute view.

CREDENTIALS ARE TENANT DATA (F8.2)
----------------------------------
:meth:`GcpCloudAdapter.credentials_resolve` never trusts a caller-supplied org:
when no org is passed it derives one from the project
(:func:`db.tenant_scope.resolve_org_for_project`) and REFUSES to resolve anything
without it - a credential lookup with no tenant is exactly the cross-tenant read
the RLS work removed. The row query itself runs INSIDE
:func:`db.tenant_scope.org_scope_sync`, so Postgres row-level security pins the
same org while the SQL repeats the predicate as defence in depth. Secrets stay in
OpenBao; the vault path mirrors the writer in ``routers/cloud_credentials.py``
(``tenant_id`` = the credential OWNER's user id, ``provider`` = ``gcp``), and no
secret value is ever logged - only outcomes.

PRICING FAILS CLOSED
--------------------
Numbers come exclusively from ingested ``gcp_catalog`` snapshots via
:mod:`services.pricing`. No snapshot, no readable rate, unpriceable unit =>
``PriceQuote.unknown(...)``. Never ``0.0``: a fabricated zero is
indistinguishable from "free" and has burned budgets before (F3.2).

LAZY IMPORTS
------------
Mirroring :mod:`services.cloud_adapters.aws`: importing this module must never
pull httpx, SQLAlchemy, google-auth or the secret-store stack. Third-party
imports happen inside the functions that need them, so the pure-unit suite stays
millisecond-fast and a GCP-less installation still boots.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from services.cloud_adapters.types import (
    CloudName,
    CredentialsResult,
    DriftDelta,
    PriceQuote,
    ResourceRef,
)

logger = logging.getLogger(__name__)


#: Curated GCP regions offered to the UI. Static on purpose, exactly like
#: :data:`services.cloud_adapters.aws.AWS_REGIONS`: the protocol verb must not
#: cost an API round trip per page load. Account-authoritative zone discovery is
#: :meth:`GcpCloudAdapter.zones_list` (Compute ``zones.list``).
GCP_REGIONS: tuple[str, ...] = (
    "us-central1",
    "us-east1",
    "us-west1",
    "us-east4",
    "northamerica-northeast1",
    "southamerica-east1",
    "europe-west1",
    "europe-west2",
    "europe-west3",
    "europe-west4",
    "europe-north1",
    "me-west1",
    "asia-east1",
    "asia-southeast1",
    "asia-northeast1",
    "australia-southeast1",
)

#: Region used when a pricing spec does not name one.
DEFAULT_REGION = "us-central1"

#: Single scope covering every read-only API this adapter touches.
GCP_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/cloud-platform",)

CLOUD_ASSET_BASE_URL = "https://cloudasset.googleapis.com/v1"
COMPUTE_BASE_URL = "https://compute.googleapis.com/compute/v1"
#: The SKU price catalogue lives on v1beta1 - v1 exposes billing ACCOUNTS only.
CLOUD_BILLING_BASE_URL = "https://cloudbilling.googleapis.com/v1beta1"

#: Environment fallback for the GCP project when an adapter is built unbound
#: (the registry hands out unbound instances). These are the STANDARD Google SDK
#: variable names, not platform inventions.
PROJECT_ENV_VARS: tuple[str, ...] = ("GOOGLE_CLOUD_PROJECT", "GCP_PROJECT_ID")

REQUEST_TIMEOUT_SECONDS = 30.0
PAGE_SIZE = 500

#: Hard ceiling on paging. A runaway listing must degrade into a PARTIAL but
#: labelled inventory rather than pinning a worker forever.
MAX_PAGES = 40

#: ``cloud_credentials.kind`` values this adapter can actually use
#: (subset of ``SUPPORTED_CREDENTIAL_KINDS`` enforced by migration 013).
GCP_CREDENTIAL_KINDS: frozenset[str] = frozenset({"gcp_sa_key", "gcp_wif"})

#: Asset types enumerated for brownfield inventory. Deliberately the types the
#: generator can adopt; growing this tuple is the whole of "support another type".
INVENTORY_ASSET_TYPES: tuple[str, ...] = (
    "compute.googleapis.com/Instance",
    "compute.googleapis.com/Disk",
    "compute.googleapis.com/Address",
    "compute.googleapis.com/Subnetwork",
    "container.googleapis.com/Cluster",
    "sqladmin.googleapis.com/DatabaseInstance",
    "storage.googleapis.com/Bucket",
    "run.googleapis.com/Service",
    "bigquery.googleapis.com/Dataset",
)

#: Asset type -> the normalised resource-type slug the platform uses elsewhere
#: (``aws_instance`` style). Anything unmapped falls back to
#: ``gcp_<snake_case(type)>`` so a new asset type still yields a usable slug.
ASSET_RESOURCE_SLUGS: dict[str, str] = {
    "compute.googleapis.com/Instance": "gcp_compute_instance",
    "compute.googleapis.com/Disk": "gcp_compute_disk",
    "compute.googleapis.com/Address": "gcp_compute_address",
    "compute.googleapis.com/Subnetwork": "gcp_compute_subnetwork",
    "container.googleapis.com/Cluster": "gcp_container_cluster",
    "sqladmin.googleapis.com/DatabaseInstance": "gcp_sql_database_instance",
    "storage.googleapis.com/Bucket": "gcp_storage_bucket",
    "run.googleapis.com/Service": "gcp_cloud_run_service",
    "bigquery.googleapis.com/Dataset": "gcp_bigquery_dataset",
}

#: Reverse map, used by drift to ask CAI only about the types we were handed.
SLUG_ASSET_TYPES: dict[str, str] = {
    slug: asset_type for asset_type, slug in ASSET_RESOURCE_SLUGS.items()
}

#: Columns pulled from ``cloud_credentials`` (order matters for row mapping).
_CREDENTIAL_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "provider",
    "kind",
    "user_id",
    "project_id",
    "is_active",
    "org_id",
)

#: Org-scoped credential lookup. ``org_id`` is part of the WHERE clause ON
#: PURPOSE: RLS already enforces it, and a query that only RLS protects is one
#: migration away from leaking (see ``tests/isolation``).
_CREDENTIAL_ROW_SQL = """
SELECT cc.id, cc.name, cc.provider, cc.kind, cc.user_id, cc.project_id,
       cc.is_active, CAST(cc.org_id AS VARCHAR) AS org_id
FROM cloud_credentials cc
WHERE cc.project_id = :project_id
  AND LOWER(cc.provider) = 'gcp'
  AND cc.is_active
  AND CAST(cc.org_id AS VARCHAR) = :org_id
ORDER BY cc.updated_at DESC, cc.id ASC
LIMIT 1
"""


class GcpAdapterError(RuntimeError):
    """Raised when a GCP verb cannot proceed for a LOCAL, fixable reason.

    Distinct from vendor failures (those surface as exceptions from the HTTP
    layer) and from :class:`CloudFeatureNotImplemented` (roadmap gaps): this is
    "you did not configure what this call needs", with the fix named in the
    message. Loud beats silent, per house style.
    """


# ---------------------------------------------------------------------------
# Small pure helpers (no I/O - unit-testable in isolation)
# ---------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    """Scalar -> stripped ``str`` or ``None``."""
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    text = str(value).strip()
    return text or None


def _utc_now_iso() -> str:
    """ISO-8601 UTC stamp for :class:`CredentialsResult.resolved_at`."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _snake_case(name: str) -> str:
    """``DatabaseInstance`` -> ``database_instance`` (slug fragments only)."""
    out: list[str] = []
    for index, char in enumerate(name):
        if char.isupper() and index and not name[index - 1].isupper():
            out.append("_")
        out.append(char.lower())
    return "".join(out)


def asset_resource_slug(asset_type: Any) -> str:
    """Map a CAI ``assetType`` onto the platform's normalised type slug."""
    declared = _text(asset_type)
    if not declared:
        return "gcp_asset"
    if declared in ASSET_RESOURCE_SLUGS:
        return ASSET_RESOURCE_SLUGS[declared]
    _, _, kind = declared.rpartition("/")
    return f"gcp_{_snake_case(kind or declared)}"


def asset_location(asset: Mapping[str, Any]) -> str | None:
    """Locality of one CAI asset (zone when the asset is zonal, else region)."""
    location = asset.get("resourceLocation")
    if isinstance(location, dict):
        current = location.get("currentLocations")
        if isinstance(current, list) and current:
            return _text(current[0])
    return _text(asset.get("location"))


def in_region(location: str | None, region: str) -> bool:
    """Does a zone/region belong to the requested region?

    Zone strings START WITH their region (``us-central1-a`` in ``us-central1``),
    which is the only relationship GCP offers between the two spellings.
    """
    if not location:
        return False
    target = (region or "").strip().lower()
    if not target:
        return True
    located = location.strip().lower()
    return located == target or located.startswith(target + "-")


def asset_labels(asset: Mapping[str, Any]) -> dict[str, str]:
    """Labels/tags of one asset, flattened to ``{key: value}``.

    Three shapes occur in CAI payloads: GCP ``labels`` (already a flat map),
    Compute-style ``tags`` (``{"items": [{"keys": [...], "values": [...]}]}``)
    and the older ``tags`` dict-of-lists. All collapse to one comparable dict so
    drift comparison has a single vocabulary.
    """
    data = asset.get("resourceData")
    body: Mapping[str, Any] = data if isinstance(data, dict) else {}

    labels = body.get("labels")
    if isinstance(labels, dict) and labels:
        return {str(k): str(v) for k, v in labels.items()}

    tags = body.get("tags")
    collected: dict[str, str] = {}
    if isinstance(tags, dict):
        items = tags.get("items")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                keys = item.get("keys") or item.get("key")
                values = item.get("values") or item.get("value")
                key_list = [str(k) for k in keys] if isinstance(keys, list) else (
                    [str(keys)] if keys else []
                )
                value_list = [str(v) for v in values] if isinstance(values, list) else (
                    [str(values)] if values else []
                )
                for key in key_list:
                    collected[key] = ",".join(value_list)
        else:
            for key, value in tags.items():
                if isinstance(value, list):
                    collected[str(key)] = ",".join(str(entry) for entry in value)
                elif value is not None:
                    collected[str(key)] = str(value)
    return collected


# ---------------------------------------------------------------------------
# Transport (lazy httpx) + authentication (lazy google-auth)
# ---------------------------------------------------------------------------


def _httpx_requester(timeout: float) -> Callable[[str, dict[str, str]], dict[str, Any]]:
    """Build the default GET requester - the ONLY place httpx is imported."""
    # Lazy on purpose: importing this module must never pull httpx.
    import httpx

    def _request(url: str, headers: dict[str, str]) -> dict[str, Any]:
        with httpx.Client(timeout=timeout) as client:
            response = client.get(url, headers=headers)
            response.raise_for_status()
            payload = response.json()
        return payload if isinstance(payload, dict) else {}

    return _request


def default_token_supplier(
    *,
    service_account_info: Mapping[str, Any] | None = None,
    scopes: tuple[str, ...] = GCP_SCOPES,
) -> Callable[[], str]:
    """OAuth2 bearer-token supplier backed by ``google-auth`` (imported lazily).

    Resolution order mirrors the Google SDKs: an explicit service-account key
    when one was handed in, otherwise Application Default Credentials (the
    metadata server / ``GOOGLE_APPLICATION_CREDENTIALS`` / ``gcloud auth
    application-default`` chain). Tokens are minted on DEMAND and reused by the
    credentials object, which refreshes itself when close to expiry.

    Returns:
        Zero-argument callable returning a bearer token.

    Raises:
        GcpAdapterError: when ``google-auth`` is not installed, or no
            credentials can be found - naming the fix instead of surfacing an
            opaque ``DefaultCredentialsError`` much later.
    """
    try:
        from google.auth.transport.requests import Request
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise GcpAdapterError(
            "google-auth is required to call GCP APIs (pip install google-auth)"
        ) from exc

    def _supply() -> str:
        if service_account_info:
            from google.oauth2 import service_account

            # Bound through ``Any``: google-auth ships no signature for this
            # constructor, so a direct call trips mypy's disallow_untyped_calls
            # far louder than the value deserves. Runtime behaviour unchanged.
            factory: Any = service_account.Credentials.from_service_account_info
            credentials = factory(dict(service_account_info), scopes=list(scopes))
        else:
            from google.auth import default as google_auth_default

            credentials, _project = google_auth_default(scopes=list(scopes))
        if not getattr(credentials, "valid", False):
            credentials.refresh(Request())
        token = getattr(credentials, "token", None)
        if not token:
            raise GcpAdapterError("GCP credential produced no access token")
        return str(token)

    return _supply


class GcpRestClient:
    """Tiny authenticated GET-over-REST client for the GCP APIs used here.

    Deliberately NOT a generic SDK shim: one ``get_json``, one paging loop, and
    both collaborators injectable so a unit test never dials Google.

    Args:
        token_supplier: Zero-arg callable returning a bearer token. Built lazily
            by :func:`default_token_supplier` when omitted.
        requester: ``(url, headers) -> parsed-json-dict`` callable. Defaults to
            the lazy-httpx implementation.
        timeout: Seconds for a single request.
    """

    def __init__(
        self,
        *,
        token_supplier: Callable[[], str] | None = None,
        requester: Callable[[str, dict[str, str]], dict[str, Any]] | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self.timeout = timeout
        self._token_supplier = token_supplier
        self._requester = requester

    def get_json(self, url: str, params: Mapping[str, str] | None = None) -> dict[str, Any]:
        """GET one URL and return its JSON body (``{}`` when not an object)."""
        headers = {"Accept": "application/json"}
        token = self._bearer_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        query = dict(params or {})
        requester = self._requester or _httpx_requester(self.timeout)
        payload = requester(_with_query(url, query), headers)
        return payload if isinstance(payload, dict) else {}

    def pages(
        self,
        url: str,
        params: Mapping[str, str] | None = None,
        *,
        page_param: str = "pageToken",
        token_field: str = "nextPageToken",
        max_pages: int = MAX_PAGES,
    ) -> Iterator[dict[str, Any]]:
        """Walk a paginated listing, yielding each PAGE BODY.

        Paging parameters are spelled differently per API (``pageToken`` for
        CAI/Billing), so the knob is exposed rather than assumed. Stops at
        :data:`MAX_PAGES` by construction: a partial listing is recoverable, a
        hung worker is not.
        """
        query = dict(params or {})
        for _ in range(max(1, max_pages)):
            body = self.get_json(url, query)
            yield body
            token = _text(body.get(token_field))
            if not token:
                return
            query[page_param] = token

    def _bearer_token(self) -> str | None:
        if self._token_supplier is None:
            self._token_supplier = default_token_supplier()
        return _text(self._token_supplier())


def _with_query(url: str, params: Mapping[str, str]) -> str:
    """Append non-empty query parameters to a URL (percent-encoded)."""
    pairs = [(key, value) for key, value in params.items() if value not in (None, "")]
    if not pairs:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urlencode(pairs)}"


# ---------------------------------------------------------------------------
# Credential helpers (lazy DB / OpenBao imports)
# ---------------------------------------------------------------------------


def resolve_project_org(project_id: str) -> str | None:
    """Organisation owning a project (F8.2 attribution rule).

    Indirected through this function so tests (and any future caller) can swap
    the tenancy lookup without touching the adapter. Never raises: "no tenant
    context" is a legitimate answer, and callers treat it as FAIL CLOSED.
    """
    if not project_id:
        return None
    try:
        from db.tenant_scope import resolve_org_for_project

        return resolve_org_for_project(project_id)
    except Exception:
        logger.debug("gcp adapter: org resolution unavailable", exc_info=True)
        return None


def default_secret_reader(
    tenant_id: str, secret_name: str, provider: str = "gcp"
) -> dict[str, Any]:
    """Decrypt one cloud credential from OpenBao into a plain dict.

    Byte-for-byte the same convention as the WRITER in
    ``routers/cloud_credentials.py`` (``tenant_id`` = credential owner,
    ``provider`` = cloud slug), because a reader that guesses a different vault
    path would report "no credentials" for secrets that plainly exist. Imported
    lazily: the secret-store stack is heavy and must not load on import.

    Raises:
        Exception: whatever the store raises (missing secret, denied read), or
            :class:`GcpAdapterError` when the stored value decodes to something
            other than an object. SECRET VALUES ARE NEVER LOGGED - callers turn
            the failure into an outcome, not a traceback in the logs.
    """
    from modules.secret_store.config import SecretStoreConfig
    from modules.secret_store.secret_manager import SecretManager

    manager = SecretManager(SecretStoreConfig.from_env())
    secret = manager.read_secret(tenant_id, secret_name, provider)
    raw = getattr(secret, "value", None)
    if raw is None and isinstance(secret, dict):
        raw = secret.get("value")
    decoded = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    if not isinstance(decoded, dict):
        raise GcpAdapterError("cloud credential secret did not decode to an object")
    return decoded


def _validate_gcp_payload(kind: str, payload: Mapping[str, Any]) -> str | None:
    """Sanity-check a decrypted payload against its credential KIND.

    Returns ``None`` when usable, otherwise the reason. Checking here (rather
    than letting the vendor SDK fail later) turns "authentication mysteriously
    fails" into a sentence an operator can act on.
    """
    if kind == "gcp_sa_key":
        if not _text(payload.get("client_email")):
            return "gcp_sa_key payload is missing 'client_email'"
        if not _text(payload.get("private_key")):
            return "gcp_sa_key payload is missing 'private_key'"
        return None
    if kind == "gcp_wif":
        if not _text(payload.get("workload_identity_provider")):
            return "gcp_wif payload is missing 'workload_identity_provider'"
        if not (_text(payload.get("service_account")) or _text(payload.get("audience"))):
            return "gcp_wif payload is missing 'service_account'/'audience'"
        return None
    return f"unsupported GCP credential kind {kind!r}"


def _row_dict(row: Any) -> dict[str, Any]:
    """Map one driver row onto :data:`_CREDENTIAL_COLUMNS` whatever its shape.

    Handles the three shapes the platform actually meets: plain dicts (some
    adapters), SQLAlchemy ``Row`` objects (whose ``_mapping`` is a ``RowMapping``,
    NOT a ``dict`` - the classic silent-empty-dict trap) and positional sequences.
    """
    if row is None:
        return {}
    if isinstance(row, dict):
        return {column: row.get(column) for column in _CREDENTIAL_COLUMNS}

    mapping = getattr(row, "_mapping", None)
    read = getattr(mapping, "get", None) if mapping is not None else None
    if callable(read):
        return {column: read(column) for column in _CREDENTIAL_COLUMNS}

    keys = getattr(row, "keys", None)
    if callable(keys):
        try:
            as_dict = {str(key): row[key] for key in keys()}
        except Exception:  # noqa: BLE001 - fall through to positional handling
            as_dict = {}
        if as_dict:
            return {column: as_dict.get(column) for column in _CREDENTIAL_COLUMNS}

    if isinstance(row, (list, tuple)):
        return {
            column: (row[position] if position < len(row) else None)
            for position, column in enumerate(_CREDENTIAL_COLUMNS)
        }
    return {}


# ---------------------------------------------------------------------------
# Terms loading (delegates to services.pricing)
# ---------------------------------------------------------------------------


def default_terms_loader(
    service_code: str, region: str | None = None
) -> tuple[list[dict[str, Any]], str | None]:
    """Load ingested price terms for one GCP service+region from the database.

    Reuses :func:`services.pricing.load_terms` (the package's single read path)
    and then FILTERS by service code, so an AWS snapshot sharing the table can
    never price a GCP spec. Fail-closed: any database trouble yields ``([], None)``
    and the caller renders UNKNOWN.

    Returns:
        ``(terms, prices_as_of)``.
    """
    try:
        from db.db_provider import db_provider
        from services.pricing import canonical_service_code, load_terms

        bundle = load_terms(getattr(db_provider, "adapter", None), region)
    except Exception as exc:  # noqa: BLE001 - pricing must degrade, not explode
        logger.warning("GCP price terms unavailable: %s", exc)
        return [], None

    wanted = canonical_service_code(service_code)
    terms = [
        term
        for term in (bundle.get("terms") or [])
        if isinstance(term, dict)
        and canonical_service_code(term.get("service_code")) == wanted
    ]
    return terms, bundle.get("prices_as_of")


# ---------------------------------------------------------------------------
# The adapter
# ---------------------------------------------------------------------------


class GcpCloudAdapter:
    """Concrete :class:`~services.cloud_adapters.protocol.CloudAdapter` for GCP.

    Args:
        project_id: GCP project the verbs operate on. Falls back to
            :data:`PROJECT_ENV_VARS` when omitted (the registry hands out
            unbound adapters); verbs that need it raise :class:`GcpAdapterError`
            naming the variable rather than guessing a project.
        org_id: Organisation for credential resolution. Normally LEFT EMPTY so
            F8.2 derives it from the project; supplying it is for background
            workers, which have no request context and must name their tenant.
        region: Default region for pricing specs that do not name one.
        client: Pre-built :class:`GcpRestClient` (tests, live smoke).
        terms_loader: ``(service_code, region) -> (terms, prices_as_of)``
            override for pricing (tests, air-gapped installs).
        db_engine: Engine handed to :func:`db.tenant_scope.org_scope_sync`
            (tests / alternate pools). Defaults to the shared platform engine.
        secret_reader: ``(tenant_id, secret_name, provider) -> dict`` override
            for the OpenBao read (tests).
    """

    def __init__(
        self,
        *,
        project_id: str | None = None,
        org_id: str | None = None,
        region: str = DEFAULT_REGION,
        client: GcpRestClient | None = None,
        terms_loader: Callable[[str, str | None], tuple[list[dict[str, Any]], str | None]] | None = None,
        db_engine: Any = None,
        secret_reader: Callable[[str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.project_id = _text(project_id)
        self.org_id = _text(org_id)
        self.region = _text(region) or DEFAULT_REGION
        self._client = client
        self._terms_loader = terms_loader
        self.db_engine = db_engine
        self._secret_reader = secret_reader

    # -- protocol ------------------------------------------------------------

    def cloud_name(self) -> CloudName:
        """Report the cloud slug this adapter implements."""
        return CloudName.GCP

    def capabilities(self) -> dict[str, bool]:
        """Verb support matrix surfaced by ``GET /api/clouds``.

        Unlike the AWS adapter (inventory/drift still owned by F6.1/F2.4), GCP
        ships all five verbs: Cloud Asset Inventory backs both inventory and
        drift, the Billing catalogue backs pricing. Advertising a verb here is a
        promise this class keeps - an unbound project raises loudly rather than
        answering with an empty list that reads as "nothing exists".
        """
        return {
            "credentials": True,
            "pricing": True,
            "inventory": True,
            "drift": True,
            "regions": True,
        }

    def credentials_resolve(
        self, project_id: str, *, org_id: str | None = None
    ) -> CredentialsResult:
        """Resolve the project's GCP credential, scoped to ITS ORGANISATION.

        Flow: org (given, else derived from the project) -> org-scoped
        ``cloud_credentials`` row inside an RLS tenant scope -> OpenBao read ->
        kind-specific payload sanity check. Every failure is returned as
        ``ok=False`` WITH A REASON, because the protocol promises an outcome
        object rather than an exception, and an operator debugging a broken
        project needs the sentence, not a stack trace.

        Args:
            project_id: Platform project whose GCP credential is wanted.
            org_id: Explicit tenant (background jobs). Falls back to the
                adapter's configured ``org_id``, then to the project's own org,
                so a request path never has to name a tenant itself.

        Returns:
            :class:`CredentialsResult` - ``ok=True`` with the winning ``kind``
            when usable credentials exist, otherwise ``ok=False`` + ``error``.
        """
        outcome, _payload = self._resolve(project_id, org_id)
        return outcome

    def _resolve(
        self, project_id: str, org_id: str | None
    ) -> tuple[CredentialsResult, dict[str, Any]]:
        """Shared credential machinery: verdict + decrypted payload.

        Split out so :meth:`credentials_resolve` (protocol verb, verdict only)
        and :meth:`credential_bundle` (needs the payload) cannot drift apart -
        one lookup, one secret read, one set of reasons.
        """
        platform_project = _text(project_id)
        if not platform_project:
            return CredentialsResult(ok=False, error="project_id is required"), {}

        # Argument first (a worker naming its tenant), then the adapter's own
        # configured org, and only then the F8.2 project attribution rule.
        org = _text(org_id) or self.org_id or resolve_project_org(platform_project)
        if not org:
            # F8.2 fail-closed: no tenant, no credential. Never widen the query.
            logger.warning(
                "GCP credential resolution refused: no org context for project %s",
                platform_project,
            )
            return (
                CredentialsResult(
                    ok=False,
                    error=(
                        "no organisation context for project "
                        f"'{platform_project}'; refusing an unscoped credential lookup (F8.2)"
                    ),
                ),
                {},
            )

        try:
            row = self._credential_row(platform_project, org)
        except Exception as exc:  # noqa: BLE001 - report, never leak, never crash
            logger.warning("GCP credential lookup failed for project %s", platform_project)
            return CredentialsResult(ok=False, error=f"credential lookup failed: {exc}"), {}

        if not row:
            return (
                CredentialsResult(
                    ok=False,
                    error=(
                        f"no active GCP credential for project '{platform_project}' "
                        "(cloud_credentials.provider='gcp')"
                    ),
                ),
                {},
            )

        kind = _text(row.get("kind")) or ""
        if kind not in GCP_CREDENTIAL_KINDS:
            return (
                CredentialsResult(
                    ok=False,
                    kind=kind or None,
                    error=(
                        f"credential '{row.get('name')}' has kind '{kind or '<unset>'}', "
                        "which is not a GCP kind (gcp_sa_key / gcp_wif)"
                    ),
                ),
                {},
            )

        try:
            payload = self._secret_payload(row)
        except Exception as exc:  # noqa: BLE001 - the store's message is the diagnosis
            logger.warning(
                "GCP credential '%s' could not be read from the secret store",
                row.get("name"),
            )
            return (
                CredentialsResult(
                    ok=False, kind=kind, error=f"secret store read failed: {exc}"
                ),
                {},
            )

        problem = _validate_gcp_payload(kind, payload)
        if problem:
            return CredentialsResult(ok=False, kind=kind, error=problem), {}

        return CredentialsResult(ok=True, kind=kind, resolved_at=_utc_now_iso()), payload

    def inventory_list(self, region: str) -> list[ResourceRef]:
        """Enumerate existing resources in a region (brownfield import, F6.1).

        Source: Cloud Asset Inventory (rationale in the module docstring). Assets
        outside the requested region are dropped, and the result is SORTED so a
        repeated scan produces a byte-identical inventory instead of reshuffling
        every diff downstream.

        Args:
            region: Region (or zone) to enumerate, e.g. ``us-central1``.

        Returns:
            :class:`ResourceRef` list, ordered by ``(resource_type, cloud_id)``.

        Raises:
            GcpAdapterError: when no GCP project is bound to this adapter.
        """
        target = _text(region)
        if not target:
            raise GcpAdapterError("inventory_list requires a region (e.g. 'us-central1')")

        project = self.require_project()
        refs: list[ResourceRef] = []
        for page in self.client().pages(
            f"{CLOUD_ASSET_BASE_URL}/projects/{project}/assets",
            {
                "assetTypes": ",".join(INVENTORY_ASSET_TYPES),
                "pageSize": str(PAGE_SIZE),
            },
        ):
            assets = page.get("assets")
            if not isinstance(assets, list):
                continue
            for asset in assets:
                if not isinstance(asset, dict):
                    continue
                location = asset_location(asset)
                if not in_region(location, target):
                    continue
                cloud_id = _text(asset.get("name"))
                if not cloud_id:
                    continue
                refs.append(
                    ResourceRef(
                        cloud_id=cloud_id,
                        resource_type=asset_resource_slug(asset.get("assetType")),
                        region=location or target,
                        tags=asset_labels(asset),
                    )
                )
        refs.sort(key=lambda ref: (ref.resource_type, ref.cloud_id))
        logger.debug(
            "GCP inventory: %d asset(s) in %s for project %s", len(refs), target, project
        )
        return refs

    def pricing_lookup(self, resource_spec: dict) -> PriceQuote:
        """Price one GCP resource spec from ingested ``gcp_catalog`` snapshots.

        Delegates the MATCHING and the ARITHMETIC to
        :class:`services.pricing.resolver.PriceResolver` - this method only
        translates the spec, loads the right slice of terms and refuses to
        invent numbers.

        Args:
            resource_spec: ``{"service": "ComputeEngine", "region": "us-central1",
                "instance_type": "n2-standard-4", ...}``.

        Returns:
            A :class:`PriceQuote` (usually a ``ResolvedQuote``) - ``KNOWN`` with
            a Decimal ``monthly_usd`` when a real rate matched, otherwise the
            fail-closed UNKNOWN variant. NEVER ``0.0``.
        """
        spec: dict[str, Any] = dict(resource_spec) if isinstance(resource_spec, dict) else {}
        service = _text(spec.get("service")) or _text(spec.get("service_code"))
        region = _text(spec.get("region")) or self.region

        if not service:
            return PriceQuote.unknown(
                service_code=None,
                note="spec carries no 'service'; refusing to guess a GCP price",
            )

        terms, prices_as_of = (self._terms_loader or default_terms_loader)(service, region)
        if not terms:
            return PriceQuote.unknown(
                service_code=service,
                note=(
                    f"no ingested gcp_catalog snapshot for service='{service}' "
                    f"region='{region}'; run GcpCloudAdapter.sync_pricing() first"
                ),
            )

        from services.pricing import PriceResolver

        quote = PriceResolver(terms, prices_as_of=prices_as_of).lookup(
            {**spec, "service": service, "region": region}
        )
        logger.debug(
            "GCP pricing: service=%s region=%s status=%s",
            service,
            region,
            getattr(quote.price_status, "value", quote.price_status),
        )
        return quote

    def drift_query(self, resources: list[ResourceRef]) -> list[DriftDelta]:
        """Compare declared intent against observed GCP state (F2.4).

        Observed state comes from Cloud Asset Inventory; DECLARED state is what
        the caller asserted on each :class:`ResourceRef` (its ``tags``), because
        the protocol hands the adapter refs rather than a Terraform state file.
        Two comparisons are made, and both are honest about their limits:

        * ``exists`` - a ref CAI cannot find anymore is reported as removal
          drift (``declared=True, recorded=False``) instead of silence;
        * ``labels`` - the label/tag map disagrees with what we believed.

        Attributes we do NOT observe (machine type churn, disk resizing, ...) are
        left alone rather than guessed: a drift detector that reports fiction is
        worse than one that reports less.

        Args:
            resources: References to check. Non-``ResourceRef`` entries ignored.

        Returns:
            One :class:`DriftDelta` per disagreeing attribute, input order kept.
        """
        refs = [ref for ref in (resources or []) if isinstance(ref, ResourceRef)]
        if not refs:
            return []

        project = self.require_project()
        observed = self._observe(project, refs)

        deltas: list[DriftDelta] = []
        for ref in refs:
            asset = observed.get(ref.cloud_id)
            if asset is None:
                deltas.append(
                    DriftDelta(resource=ref, attribute="exists", declared=True, recorded=False)
                )
                continue
            labels = asset_labels(asset)
            declared = {str(key): str(value) for key, value in (ref.tags or {}).items()}
            if declared != labels:
                deltas.append(
                    DriftDelta(
                        resource=ref, attribute="labels", declared=declared, recorded=labels
                    )
                )
        return deltas

    def regions_list(self) -> list[str]:
        """Curated static GCP region list (see :data:`GCP_REGIONS`)."""
        return list(GCP_REGIONS)

    # -- GCP-specific extras (outside the protocol) --------------------------

    def zones_list(self, region: str | None = None) -> list[str]:
        """Authoritative zone list from Compute ``zones.list``.

        Exists because :meth:`regions_list` is static by contract, while a real
        deployment needs to know which ZONES this project may actually use
        (regional restrictions, sovereign partitions). Strongly consistent,
        unlike the CAI listings used for inventory/drift.

        Args:
            region: Keep only zones inside this region; ``None`` lists all.

        Returns:
            Sorted zone names, e.g. ``["us-central1-a", "us-central1-b"]``.
        """
        project = self.require_project()
        target = _text(region)
        # Compute's zones.list has no region selector, so the narrowing happens
        # here: a zone belongs to a region iff its NAME starts with "<region>-".
        url = f"{COMPUTE_BASE_URL}/projects/{project}/zones"
        zones: list[str] = []
        for page in self.client().pages(url, {"maxResults": str(PAGE_SIZE)}):
            for zone in page.get("items") or []:
                if not isinstance(zone, dict):
                    continue
                name = _text(zone.get("name"))
                if name and in_region(name, target or ""):
                    zones.append(name)
        return sorted(set(zones))

    def sync_pricing(
        self,
        service_code: str,
        region: str | None = None,
        *,
        adapter: Any = None,
        effective_date: str | None = None,
    ) -> Any:
        """Fetch the Billing catalogue and persist it as a ``gcp_catalog`` snapshot.

        The operational counterpart of :meth:`pricing_lookup`: without this, the
        resolver has no GCP terms and every quote correctly reports UNKNOWN.
        Writing goes through :func:`services.pricing.ingest_gcp_skus`, so the
        snapshot is immutable, checksummed and labelled with its provenance.

        Args:
            service_code: GCP service the snapshot describes (``ComputeEngine``).
            region: Snapshot region coordinate; defaults to ``self.region``.
            adapter: DB adapter for the write (``db_provider.adapter``); ``None``
                performs a normalise-only dry run.
            effective_date: Overrides "today UTC" on the snapshot.

        Returns:
            Whatever :func:`services.pricing.ingest_gcp_skus` returns - a summary
            dict from sync callers, a coroutine from async ones (the package's
            ``allow_sync_or_async`` contract).
        """
        from services.pricing import ingest_gcp_skus

        project = self.require_project()
        target_region = _text(region) or self.region
        skus: list[dict[str, Any]] = []
        for page in self.client().pages(
            f"{CLOUD_BILLING_BASE_URL}/projects/{project}/skus",
            {"pageSize": str(PAGE_SIZE)},
        ):
            resources = page.get("resources")
            if isinstance(resources, list):
                skus.extend(entry for entry in resources if isinstance(entry, dict))
        logger.debug(
            "GCP catalogue: %d sku resource(s) for project %s", len(skus), project
        )
        return ingest_gcp_skus(
            adapter,
            skus,
            service_code,
            target_region,
            effective_date=effective_date,
        )

    def credential_bundle(
        self, project_id: str, *, org_id: str | None = None
    ) -> dict[str, Any]:
        """Resolve AND decrypt a project's GCP credential in one step.

        For callers that need the PAYLOAD (building a vendor client, minting a
        WIF token), not merely the verdict :meth:`credentials_resolve` returns -
        the protocol verb deliberately withholds secret material.

        Args:
            project_id: Platform project owning the credential.
            org_id: Explicit tenant override (background jobs).

        Returns:
            ``{"kind": str, "payload": dict}``.

        Raises:
            GcpAdapterError: when resolution fails; the message is the reason
                :meth:`credentials_resolve` would have reported.
        """
        outcome, payload = self._resolve(project_id, org_id)
        if not outcome.ok:
            raise GcpAdapterError(outcome.error or "GCP credential resolution failed")
        return {"kind": outcome.kind, "payload": payload}

    # -- internals -----------------------------------------------------------

    def require_project(self) -> str:
        """Bound GCP project id, or a loud error naming the fix.

        Raises:
            GcpAdapterError: when neither the constructor nor
                :data:`PROJECT_ENV_VARS` supplied a project.
        """
        if self.project_id:
            return self.project_id
        for name in PROJECT_ENV_VARS:
            candidate = _text(os.environ.get(name))
            if candidate:
                return candidate
        raise GcpAdapterError(
            "no GCP project bound to this adapter - construct it with "
            f"project_id=... or set {' or '.join(PROJECT_ENV_VARS)}"
        )

    def client(self) -> GcpRestClient:
        """Lazily-built :class:`GcpRestClient` (constructor value wins)."""
        if self._client is None:
            self._client = GcpRestClient()
        return self._client

    def _credential_row(self, project_id: str, org_id: str) -> dict[str, Any]:
        """Org-scoped ``cloud_credentials`` row for this project (or ``{}``).

        Runs inside :func:`db.tenant_scope.org_scope_sync` so the transaction
        pins ``app.current_org_id`` (RLS enforces the tenant on Postgres) WHILE
        the SQL repeats the org predicate - belt and braces, because the SQL is
        what a reviewer can read.

        SYNCHRONOUS ON PURPOSE: the protocol verb is sync (``repositories/``
        speaks sync SQL for the same reason), so this borrows the shared sync
        engine rather than growing an event loop inside a request. One indexed
        primary-key lookup per credential resolution - not a hot path.
        """
        # Lazy: SQLAlchemy is heavy and must not load at import time.
        from sqlalchemy import text

        from db.tenant_scope import org_scope_sync

        with org_scope_sync(org_id, engine=self.db_engine) as connection:
            rows = connection.execute(
                text(_CREDENTIAL_ROW_SQL),
                {"project_id": project_id, "org_id": org_id},
            ).fetchall()
        return _row_dict(rows[0]) if rows else {}

    def _secret_payload(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """Decrypt the credential row's OpenBao secret (writer-compatible path)."""
        reader = self._secret_reader or default_secret_reader
        payload = reader(
            _text(row.get("user_id")) or "", _text(row.get("name")) or "", "gcp"
        )
        if not isinstance(payload, dict):
            raise GcpAdapterError("cloud credential secret did not decode to an object")
        return payload

    def _observe(
        self, project: str, refs: list[ResourceRef]
    ) -> dict[str, dict[str, Any]]:
        """Index observed CAI assets by name, asking only about needed types."""
        # Ask CAI only about the types we were handed. An UNMAPPED slug widens
        # the request to the whole inventory instead of narrowing it to a guess:
        # a wrongly-filtered query would report a perfectly alive resource as
        # removed, and false drift is worse than a slower scan.
        slugs = {SLUG_ASSET_TYPES.get(ref.resource_type) for ref in refs}
        if None in slugs:
            asset_types = list(INVENTORY_ASSET_TYPES)
        else:
            asset_types = sorted(slug for slug in slugs if slug)
        observed: dict[str, dict[str, Any]] = {}
        for page in self.client().pages(
            f"{CLOUD_ASSET_BASE_URL}/projects/{project}/assets",
            {
                "assetTypes": ",".join(asset_types),
                "pageSize": str(PAGE_SIZE),
            },
        ):
            assets = page.get("assets")
            if not isinstance(assets, list):
                continue
            for asset in assets:
                if isinstance(asset, dict):
                    name = _text(asset.get("name"))
                    if name:
                        observed[name] = asset
        return observed
