# SPDX-License-Identifier: MPL-2.0
"""Brownfield discovery scanner for import sessions (EVOLUTION-PLAN F6.1).

WHAT THIS MODULE DOES
---------------------
It is the boto3 boundary of the brownfield-import wizard: given an
``import_sessions`` row (migration 032) it assumes the referenced cloud
credential, walks a FIXED, CURATED list of AWS services in ONE region, and
persists everything it saw into ``import_inventory`` grouped by
``service`` + ``resource_type``. Step 1-2 of EVOLUTION-PLAN F6; the generation
artefacts and the adoption ledger arrive with F6.3/F6.4 and are deliberately
NOT here.

WHY IT LOOKS LIKE THIS
----------------------
* **PARTIAL SCANS ARE THE FEATURE.** Every collector runs inside its own
  try/except: one throttled ``Describe*`` call, one permission-denied IAM
  listing or one malformed payload produces an entry in the session's
  ``errors`` ledger and the OTHER SERVICES STILL LAND. A brownfield account
  routinely denies half the read-only actions a fresh role gets, and sinking
  the whole session because S3 refused would teach operators to distrust the
  wizard. Credential problems are the opposite case and stay FATAL: without a
  resolvable credential there is nothing to scan, so the session goes
  ``failed`` and the exception propagates.
* **FAIL LOUD ABOUT FILTERS, NEVER SILENTLY IGNORE THEM.** Four of the eight
  services (``lambda``, ``dynamodb``, ``sqs``, ``sns``) expose their resources
  through LIST APIs that return no tags at all. When an operator narrows a
  scan by tag, those services are SKIPPED WITH A RECORDED ERROR naming the
  reason -- quietly returning "everything" (or "nothing") under a filter the
  user asked for would fabricate confidence in the resulting inventory.
* **NO EAGER SDK IMPORT.** ``boto3`` is imported LAZILY inside the one function
  that needs it (house rule established by
  :mod:`services.cloud_adapters.aws`), so importing this module costs nothing
  and unit tests never touch the wire.
* **RUNAWAY GUARDS.** Paginator loops stop at :data:`MAX_PAGES_PER_COLLECTOR`
  pages and bucket-tag enrichment is capped; a mis-scoped scan against a huge
  account must degrade to "partially listed, disclosed" rather than hang a
  worker forever.
* **NAIVE UTC TIMESTAMPS**, matching :mod:`services.remediation.autonomy` and
  every TIMESTAMP column in this database lineage.

SEAMS
-----
:func:`default_session_factory` (credential -> boto session),
:func:`default_secret_reader` (OpenBao -> credential payload) and the
duck-typed adapter (``execute_query`` / ``execute_command`` with ``%(name)s``
bind params) are all injectable, which is what lets
``tests/unit/test_import_api.py`` exercise the entire orchestration offline.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Services this scanner understands, in report order. Fixed and curated on
#: purpose: breadth here means breadth of blast radius, and every addition is
#: a collector that must be reviewed (plus a tag-filter capability judgement).
SCAN_SERVICES: tuple[str, ...] = (
    "ec2",
    "s3",
    "iam",
    "lambda",
    "rds",
    "dynamodb",
    "sqs",
    "sns",
)

#: Services whose LIST APIs expose NO tags, therefore cannot honour a tag
#: filter honestly. Scanning them under a tag filter is refused (loudly)
#: rather than approximated.
TAG_FILTER_UNSUPPORTED: frozenset[str] = frozenset({"lambda", "dynamodb", "sqs", "sns"})

#: Runaway-API guard: each paginator loop stops here and says so.
MAX_PAGES_PER_COLLECTOR = 20

#: Bucket-tag enrichment ceiling (one GetBucketTagging call per bucket).
MAX_BUCKET_TAG_LOOKUPS = 50

STATUS_PENDING = "pending"
STATUS_SCANNING = "scanning"
STATUS_SCANNED = "scanned"
STATUS_FAILED = "failed"

#: Lifecycle statuses, mirrored by the ``import_sessions_statusKnown`` CHECK
#: constraint added in migration 032.
SESSION_STATUSES: tuple[str, ...] = (
    STATUS_PENDING,
    STATUS_SCANNING,
    STATUS_SCANNED,
    STATUS_FAILED,
)

#: Credential kinds this scanner can turn into a boto session (mirrors
#: ``services.cloud_adapters.registry.SUPPORTED_CREDENTIAL_KINDS`` minus the
#: non-AWS kinds, which belong to later waves).
AWS_ASSUME_ROLE_KIND = "aws_assume_role"
AWS_ACCESS_KEY_KIND = "aws_access_key"

#: How long an assumed role is held for, seconds. Short-lived by design: the
#: scan finishes in minutes and a leaked session token should expire quickly.
DEFAULT_DURATION_SECONDS = 3600

DEFAULT_ASSUME_ROLE_SESSION_NAME = "iacgenie-import"

ERROR_TAGS_NOT_EVALUABLE = (
    "tag filters are not evaluable for service '{service}' (list APIs "
    "return no tags); scan without tag filters or pick a tag-aware service"
)

ERROR_UNKNOWN_SERVICE = "service '{service}' is not scannable by this importer"


# ---------------------------------------------------------------------------
# Small helpers (pure python, no I/O)
# ---------------------------------------------------------------------------


def _naive_utc_now() -> datetime:
    """Naive UTC timestamp for TIMESTAMP columns (house practice: no tz games)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _maybe_json(value: Any) -> Any:
    """Decode a JSON column that arrived as ``str``/``bytes``/``dict``/``None``.

    Drivers disagree: psycopg hands back ``dict`` for JSON columns while some
    adapters hand back the raw string. Tolerating both keeps callers honest
    without making them guess.
    """
    if value is None or isinstance(value, (dict, list)):
        return value
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except Exception:  # noqa: BLE001 - undecodable cell is simply unusable
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001 - a corrupt cell must not kill a listing
        logger.debug("import_discovery: unparsable JSON cell ignored")
        return None


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _normalize_service(value: Any) -> str:
    return _text(value).lower()


def _normalise_services(requested: Any) -> tuple[str, ...]:
    """Requested services -> ordered, de-duplicated, LOWERCASE names.

    ``None``/empty means "every supported service"; unknown names survive here
    so :func:`scan_account` can refuse them individually with a recorded error.
    """
    decoded: Any = requested
    if isinstance(decoded, (str, bytes)):
        decoded = _maybe_json(decoded)
    if decoded is None:
        return SCAN_SERVICES
    if isinstance(decoded, dict):  # a stray object is not a service list
        decoded = list(decoded.keys())
    if not isinstance(decoded, (list, tuple, set, frozenset)):
        return SCAN_SERVICES
    ordered: List[str] = []
    for raw in decoded:
        name = _normalize_service(raw)
        if name and name not in ordered:
            ordered.append(name)
    return tuple(ordered) or SCAN_SERVICES


def _normalise_tag_filters(filters: Any) -> Dict[str, str]:
    """``{tagKey: tagValue}`` from a JSON column, tolerating junk shapes."""
    decoded: Any = _maybe_json(filters) if not isinstance(filters, dict) else filters
    if not isinstance(decoded, dict):
        return {}
    cleaned: Dict[str, str] = {}
    for key, value in decoded.items():
        tag_key = _text(key)
        tag_value = _text(value)
        if tag_key:
            cleaned[tag_key] = tag_value
    return cleaned


def _native_filters(tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """Translate tag filters into the NATIVE EC2/RDS ``Filters`` shape.

    Server-side filtering is preferred wherever the API offers it: pushing the
    predicate into AWS means fewer pages, fewer credits burned and no chance
    of a client-side bug widening the result set.
    """
    return [
        {"Name": f"tag:{key}", "Values": [value]}
        for key, value in sorted(tag_filters.items())
    ]


def _passes_tags(tags: Any, tag_filters: Dict[str, str]) -> bool:
    """CLIENT-SIDE tag evaluation for services whose list APIs hide tags.

    Best effort by necessity: a resource with NO observed tags ({}), or one
    whose tags could not be read at all, does NOT match an active filter --
    inventing a match would smuggle unrequested resources into the inventory.
    With no filters everything passes.
    """
    if not tag_filters:
        return True
    observed = tags if isinstance(tags, dict) else {}
    return all(observed.get(key) == value for key, value in tag_filters.items())


def _tags_from_pairs(entries: Any) -> Dict[str, str]:
    """``[{"Key": k, "Value": v}]`` -> ``{k: v}`` (tolerant of missing keys)."""
    if not isinstance(entries, (list, tuple)):
        return {}
    tags: Dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = _text(entry.get("Key") or entry.get("key"))
        if not key:
            continue
        tags[key] = _text(entry.get("Value") if entry.get("Value") is not None else entry.get("value"))
    return tags


def _row(
    *,
    service: str,
    resource_type: str,
    cloud_id: str,
    name: Any = "",
    arn: Any = None,
    region: str,
    tags: Any = None,
) -> Dict[str, Any]:
    """Build one inventory row dict (the collector <-> scanner contract)."""
    return {
        "service": service,
        "resource_type": resource_type,
        "cloud_id": _text(cloud_id),
        "name": _text(name),
        "arn": _text(arn) or None,
        "region": region,
        "tags": tags if isinstance(tags, dict) else {},
    }


def _fetch_pages(
    call: Callable[[Optional[str]], Dict[str, Any]],
    *,
    token_key: str = "NextToken",
) -> List[Dict[str, Any]]:
    """Drive a ``Marker``/``NextToken`` list API, capped at the page ceiling.

    Deliberately PLAIN looping (no paginators/wranglers): the vendors' token
    names differ per API, and an explicit loop is the only thing that can be
    bounded reliably. Hitting the cap logs a warning -- a truncated listing is
    a disclosure-worthy fact, not a silent one.
    """
    pages: List[Dict[str, Any]] = []
    token: Optional[str] = None
    exhausted = False
    for _ in range(MAX_PAGES_PER_COLLECTOR):
        payload = call(token)
        if not isinstance(payload, dict):
            break
        pages.append(payload)
        token = payload.get(token_key)
        if not token:
            exhausted = True
            break
    if not exhausted:
        logger.warning(
            "import_discovery: pagination stopped at the %d-page ceiling",
            MAX_PAGES_PER_COLLECTOR,
        )
    return pages


def _items(pages: List[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    """Flatten one collection key across pages, skipping non-object entries."""
    flattened: List[Dict[str, Any]] = []
    for payload in pages:
        entries = payload.get(key)
        if not isinstance(entries, (list, tuple)):
            continue
        flattened.extend(entry for entry in entries if isinstance(entry, dict))
    return flattened


def _names(pages: List[Dict[str, Any]], key: str) -> List[str]:
    """Flatten a scalar collection key (e.g. DynamoDB ``TableNames``)."""
    flattened: List[str] = []
    for payload in pages:
        entries = payload.get(key)
        if not isinstance(entries, (list, tuple)):
            continue
        flattened.extend(_text(entry) for entry in entries if _text(entry))
    return flattened


def _arn_for_instance(account_id: Optional[str], instance_id: str, region: str) -> Optional[str]:
    """EC2 instance ARN, or ``None`` when the account id could not be read."""
    if not account_id:
        return None
    return f"arn:aws:ec2:{region}:{account_id}:instance/{instance_id}"


# ---------------------------------------------------------------------------
# Collectors (each tiny, each defensive, each returns row dicts)
# ---------------------------------------------------------------------------


def _account_id(session_bundle: Any, region: str) -> Optional[str]:
    """Caller identity account number, tolerated-absent (ARNs degrade to None)."""
    try:
        client = session_bundle.client("sts", region_name=region)
        identity = client.get_caller_identity() or {}
        return _text(identity.get("Account")) or None
    except Exception as exc:  # noqa: BLE001 - a cosmetic ARN must not fail a scan
        logger.debug("import_discovery: caller identity unreadable: %s", exc)
        return None


def _collect_ec2(session_bundle: Any, region: str, tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """EC2: instances, volumes, subnets, VPCs and security groups.

    All five Describe* APIs accept the NATIVE ``tag:`` Filters, so the tag
    predicate is pushed into AWS here (server-side, exact).
    """
    client = session_bundle.client("ec2", region_name=region)
    filters = _native_filters(tag_filters)
    account = _account_id(session_bundle, region)
    rows: List[Dict[str, Any]] = []

    reservation_pages = _fetch_pages(
        lambda token: client.describe_instances(Filters=filters, NextToken=token)
    )
    for instance in (
        reservation.get("Instances")
        for reservation in _items(reservation_pages, "Reservations")
        if isinstance(reservation.get("Instances"), (list, tuple))
    ):
        for entry in instance:
            if not isinstance(entry, dict):
                continue
            instance_id = _text(entry.get("InstanceId"))
            if not instance_id:
                continue
            tags = _tags_from_pairs(entry.get("Tags"))
            if not _passes_tags(tags, tag_filters):
                continue
            rows.append(
                _row(
                    service="ec2",
                    resource_type="instance",
                    cloud_id=instance_id,
                    name=tags.get("Name", ""),
                    arn=_arn_for_instance(account, instance_id, region),
                    region=region,
                    tags=tags,
                )
            )

    volume_pages = _fetch_pages(
        lambda token: client.describe_volumes(Filters=filters, NextToken=token)
    )
    for entry in _items(volume_pages, "Volumes"):
        volume_id = _text(entry.get("VolumeId"))
        if not volume_id:
            continue
        tags = _tags_from_pairs(entry.get("Tags"))
        if not _passes_tags(tags, tag_filters):
            continue
        rows.append(
            _row(
                service="ec2",
                resource_type="volume",
                cloud_id=volume_id,
                name=tags.get("Name", ""),
                region=region,
                tags=tags,
            )
        )

    subnet_pages = _fetch_pages(
        lambda token: client.describe_subnets(Filters=filters, NextToken=token)
    )
    for entry in _items(subnet_pages, "Subnets"):
        subnet_id = _text(entry.get("SubnetId"))
        if not subnet_id:
            continue
        tags = _tags_from_pairs(entry.get("Tags"))
        if not _passes_tags(tags, tag_filters):
            continue
        rows.append(
            _row(
                service="ec2",
                resource_type="subnet",
                cloud_id=subnet_id,
                name=_text(entry.get("CidrBlock")),
                region=region,
                tags=tags,
            )
        )

    vpc_pages = _fetch_pages(lambda token: client.describe_vpcs(Filters=filters, NextToken=token))
    for entry in _items(vpc_pages, "Vpcs"):
        vpc_id = _text(entry.get("VpcId"))
        if not vpc_id:
            continue
        tags = _tags_from_pairs(entry.get("Tags"))
        if not _passes_tags(tags, tag_filters):
            continue
        rows.append(
            _row(
                service="ec2",
                resource_type="vpc",
                cloud_id=vpc_id,
                name=_text(entry.get("CidrBlock")),
                region=region,
                tags=tags,
            )
        )

    group_pages = _fetch_pages(
        lambda token: client.describe_security_groups(Filters=filters, NextToken=token)
    )
    for entry in _items(group_pages, "SecurityGroups"):
        group_id = _text(entry.get("GroupId"))
        if not group_id:
            continue
        tags = _tags_from_pairs(entry.get("Tags"))
        if not _passes_tags(tags, tag_filters):
            continue
        rows.append(
            _row(
                service="ec2",
                resource_type="security_group",
                cloud_id=group_id,
                name=_text(entry.get("GroupName")),
                region=region,
                tags=tags,
            )
        )
    return rows


def _collect_s3(session_bundle: Any, region: str, tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """S3 buckets; tags are BEST EFFORT per bucket (a denial hides them).

    Enrichment is capped at :data:`MAX_BUCKET_TAG_LOOKUPS` buckets: a thousand
    buckets would mean a thousand serial round trips, which is exactly the
    failure mode the page ceiling exists to prevent. Beyond the cap a bucket
    simply carries ``tags = {}`` (and therefore falls out of a tagged scan).
    """
    client = session_bundle.client("s3", region_name=region)
    buckets = _items(_fetch_pages(lambda token: client.list_buckets(MaxBuckets=1000)), "Buckets")
    rows: List[Dict[str, Any]] = []
    enriched = 0
    for bucket in buckets:
        name = _text(bucket.get("Name"))
        if not name:
            continue
        tags: Dict[str, str] = {}
        if enriched < MAX_BUCKET_TAG_LOOKUPS:
            enriched += 1
            tags = _bucket_tags(client, name)
        if not _passes_tags(tags, tag_filters):
            continue
        rows.append(
            _row(
                service="s3",
                resource_type="bucket",
                cloud_id=name,
                name=name,
                arn=f"arn:aws:s3:::{name}",
                region=region,
                tags=tags,
            )
        )
    return rows


def _bucket_tags(client: Any, bucket_name: str) -> Dict[str, str]:
    """Read one bucket's tags; ANY failure degrades to ``{}`` (disclosed)."""
    try:
        payload = client.get_bucket_tagging(Bucket=bucket_name) or {}
    except Exception as exc:  # noqa: BLE001 - a denied tag read loses TAGS, not the bucket
        logger.debug("import_discovery: tags unreadable for bucket %s: %s", bucket_name, exc)
        return {}
    return _tags_from_pairs(payload.get("TagSet"))


def _collect_iam(session_bundle: Any, region: str, tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """IAM roles/users/managed policies. IAM is GLOBAL: no ``region_name``.

    Responses occasionally carry ``Tags``; when they do the filter applies
    CLIENT-SIDE, otherwise the resource is treated as untagged.
    """
    client = session_bundle.client("iam")
    specs: Tuple[Tuple[str, str, str], ...] = (
        ("role", "list_roles", "Roles"),
        ("user", "list_users", "Users"),
        ("policy", "list_managed_policies", "Policies"),
    )
    rows: List[Dict[str, Any]] = []
    for resource_type, method, collection in specs:
        pager = getattr(client, method, None)
        if not callable(pager):
            continue
        pages = _fetch_pages(lambda token, _pager=pager: _pager(Marker=token), token_key="Marker")
        for entry in _items(pages, collection):
            if resource_type == "policy":
                cloud_id = _text(entry.get("Arn")) or _text(entry.get("PolicyName"))
            else:
                cloud_id = _text(entry.get("RoleName") if resource_type == "role" else entry.get("UserName"))
            if not cloud_id:
                continue
            tags = _tags_from_pairs(entry.get("Tags"))
            if not _passes_tags(tags, tag_filters):
                continue
            rows.append(
                _row(
                    service="iam",
                    resource_type=resource_type,
                    cloud_id=cloud_id,
                    name=_text(entry.get("Arn")) or cloud_id,
                    arn=_text(entry.get("Arn")) or None,
                    region=region,
                    tags=tags,
                )
            )
    return rows


def _collect_lambda(session_bundle: Any, region: str, tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """Lambda functions. ``ListFunctions`` exposes no tags, so nothing to filter."""
    client = session_bundle.client("lambda", region_name=region)
    pages = _fetch_pages(lambda token: client.list_functions(Marker=token), token_key="Marker")
    rows: List[Dict[str, Any]] = []
    for entry in _items(pages, "Functions"):
        name = _text(entry.get("FunctionName"))
        if not name:
            continue
        rows.append(
            _row(
                service="lambda",
                resource_type="function",
                cloud_id=name,
                name=name,
                arn=_text(entry.get("FunctionArn")) or None,
                region=region,
                tags={},
            )
        )
    return rows


def _collect_rds(session_bundle: Any, region: str, tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """RDS DB instances; tag filtering is SERVER-SIDE via native Filters."""
    client = session_bundle.client("rds", region_name=region)
    filters = _native_filters(tag_filters)
    pages = _fetch_pages(lambda token: client.describe_db_instances(Filters=filters, Marker=token))
    rows: List[Dict[str, Any]] = []
    for entry in _items(pages, "DBInstances"):
        identifier = _text(entry.get("DBInstanceIdentifier"))
        if not identifier:
            continue
        rows.append(
            _row(
                service="rds",
                resource_type="db_instance",
                cloud_id=identifier,
                name=identifier,
                arn=_text(entry.get("DBInstanceArn")) or None,
                region=region,
                tags={},
            )
        )
    return rows


def _collect_dynamodb(session_bundle: Any, region: str, tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """DynamoDB tables. Names only: no ARN, no tags from ``ListTables``."""
    client = session_bundle.client("dynamodb", region_name=region)
    pages = _fetch_pages(
        lambda token: client.list_tables(ExclusiveStartTableName=token),
        token_key="LastEvaluatedTableName",
    )
    rows: List[Dict[str, Any]] = []
    for table_name in _names(pages, "TableNames"):
        rows.append(
            _row(
                service="dynamodb",
                resource_type="table",
                cloud_id=table_name,
                name=table_name,
                arn=None,
                region=region,
                tags={},
            )
        )
    return rows


def _collect_sqs(session_bundle: Any, region: str, tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """SQS queues. ``ListQueues`` returns URLs; the queue NAME is the stable id."""
    client = session_bundle.client("sqs", region_name=region)
    pages = _fetch_pages(lambda token: client.list_queues(NextToken=token))
    rows: List[Dict[str, Any]] = []
    for url in _names(pages, "QueueUrls"):
        queue_name = url.rsplit("/", 1)[-1]
        if not queue_name:
            continue
        rows.append(
            _row(
                service="sqs",
                resource_type="queue",
                cloud_id=queue_name,
                name=queue_name,
                arn=url,
                region=region,
                tags={},
            )
        )
    return rows


def _collect_sns(session_bundle: Any, region: str, tag_filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """SNS topics. ``ListTopics`` returns topic ARNs; the suffix is the id."""
    client = session_bundle.client("sns", region_name=region)
    pages = _fetch_pages(lambda token: client.list_topics(NextToken=token))
    rows: List[Dict[str, Any]] = []
    for topic_arn in _names(pages, "Topics"):
        topic_name = topic_arn.rsplit(":", 1)[-1]
        if not topic_name:
            continue
        rows.append(
            _row(
                service="sns",
                resource_type="topic",
                cloud_id=topic_name,
                name=topic_name,
                arn=topic_arn,
                region=region,
                tags={},
            )
        )
    return rows


#: service -> collector. Adding a service here is the whole of extending the
#: scanner (plus :data:`SCAN_SERVICES` and its tag-capability judgement).
_COLLECTORS: Dict[str, Callable[[Any, str, Dict[str, str]], List[Dict[str, Any]]]] = {
    "ec2": _collect_ec2,
    "s3": _collect_s3,
    "iam": _collect_iam,
    "lambda": _collect_lambda,
    "rds": _collect_rds,
    "dynamodb": _collect_dynamodb,
    "sqs": _collect_sqs,
    "sns": _collect_sns,
}


# ---------------------------------------------------------------------------
# Session opening (lazy boto3 -- the ONLY import site besides the reader)
# ---------------------------------------------------------------------------


def default_session_factory(payload: dict, kind: str, region: str) -> Any:
    """Turn a decrypted credential payload into a ready-to-use boto session.

    Args:
        payload: Decrypted OpenBao secret contents (``access_key_id`` /
            ``secret_access_key`` and/or ``role_arn`` / ``external_id``).
        kind: ``aws_assume_role`` or ``aws_access_key`` (``cloud_credentials.kind``).
        region: Region the scan targets.

    Returns:
        A ``boto3.session.Session``-compatible object exposing ``.client(...)``.

    Raises:
        ValueError: for any credential kind outside the AWS pair -- refusing
            beats handing a GCP payload to the AWS SDK and reporting nonsense.

    Notes:
        ``boto3`` is imported HERE, inside the function (house rule). Nothing
        in this module's import graph pulls the SDK, so the unit suite and any
        non-AWS deployment stay free of it. Access keys are OPTIONAL in the
        assume-role path: omitting them lets boto walk its default credential
        chain (instance profile, ECS task role, ambient env), which is how the
        platform authenticates inside AWS in the first place.
    """
    normalised_kind = _normalize_service(kind)
    if normalised_kind not in (AWS_ASSUME_ROLE_KIND, AWS_ACCESS_KEY_KIND):
        # Vetted BEFORE the SDK is dragged in: an unsupported kind is a
        # programming/configuration fault, and paying for an import to refuse
        # it would be theatre.
        raise ValueError(f"unsupported credential kind {kind!r}")

    import boto3  # noqa: PLC0415 - deliberate lazy vendor import

    target_region = _text(region) or None

    if normalised_kind == AWS_ASSUME_ROLE_KIND:
        base_kwargs: Dict[str, Any] = {}
        access_key_id = _text(payload.get("access_key_id"))
        secret_access_key = _text(payload.get("secret_access_key"))
        if access_key_id:
            base_kwargs["aws_access_key_id"] = access_key_id
        if secret_access_key:
            base_kwargs["aws_secret_access_key"] = secret_access_key
        sts = boto3.session.Session(**base_kwargs).client("sts", region_name=target_region)
        assume_kwargs: Dict[str, Any] = {
            "RoleArn": payload.get("role_arn"),
            "RoleSessionName": _text(payload.get("session_name")) or DEFAULT_ASSUME_ROLE_SESSION_NAME,
            "DurationSeconds": int(payload.get("duration_seconds") or DEFAULT_DURATION_SECONDS),
        }
        external_id = _text(payload.get("external_id"))
        if external_id:
            # Omitted entirely when absent: sending ExternalId="" makes STS reject.
            assume_kwargs["ExternalId"] = external_id
        assumed = sts.assume_role(**assume_kwargs)
        credentials = ((assumed or {}).get("Credentials") or {})
        return boto3.session.Session(
            aws_access_key_id=credentials.get("AccessKeyId"),
            aws_secret_access_key=credentials.get("SecretAccessKey"),
            aws_session_token=credentials.get("SessionToken"),
            region_name=target_region,
        )

    return boto3.session.Session(
        aws_access_key_id=_text(payload.get("access_key_id")),
        aws_secret_access_key=_text(payload.get("secret_access_key")),
        region_name=target_region,
    )


def default_secret_reader(tenant_id: str, secret_name: str, provider: str = "aws") -> dict:
    """Decrypt one cloud credential from OpenBao into a plain dict.

    Wrapped lazily because ``modules.secret_store`` drags in the Vault client
    stack; the discovery path must stay import-cheap and test-double friendly.

    Raises:
        Exception: whatever the store raises (missing secret, denied read,
            undecodable value) -- the caller converts it into a FAILED session
            with a recorded error. Secrets are never logged, only reported.
    """
    import json as _json  # noqa: PLC0415 - lazy: see module docstring

    from modules.secret_store.config import SecretStoreConfig  # noqa: PLC0415
    from modules.secret_store.secret_manager import SecretManager  # noqa: PLC0415

    manager = SecretManager(SecretStoreConfig.from_env())
    secret = manager.read_secret(tenant_id, secret_name, provider)
    raw = getattr(secret, "value", None)
    if raw is None and isinstance(secret, dict):
        raw = secret.get("value")
    decoded = _json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    if not isinstance(decoded, dict):
        raise ValueError("cloud credential secret did not decode to an object")
    return decoded


def _opens_session_how(factory: Callable[..., Any]) -> str:
    """Decide HOW to call an injected session factory, without trial-and-error.

    Introspection instead of ``try/except TypeError``: a swallowed TypeError
    would happily hide a genuine bug inside someone's factory. Recognised
    shapes: the canonical credential triple ``(payload, kind, region)``, a
    region-only callable (including a ``functools.partial`` of the former) and
    a zero-argument builder.
    """
    try:
        parameters = list(inspect.signature(factory).parameters.values())
    except (TypeError, ValueError):  # opaque callable (builtin, C object)
        return "bare"
    named = {parameter.name for parameter in parameters}
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if "payload" in named or len(positional) >= 3:
        return "triple"
    if not parameters:
        return "none"
    if "region" in named:
        return "region_keyword"
    if len(parameters) == 1:
        return "region_positional"
    return "bare"


def _bind_session_factory(
    factory: Callable[..., Any],
    *,
    payload: dict,
    kind: str,
    region: str,
) -> Callable[[], Any]:
    """Bind credential knowledge onto a factory, yielding a zero-arg builder.

    :func:`scan_account` deliberately knows NOTHING about credentials (it only
    sees a region), so whoever holds the decrypted payload binds it here.
    """
    shape = _opens_session_how(factory)
    if shape == "triple":
        return lambda: factory(payload, kind, region)
    if shape == "region_keyword":
        return lambda: factory(region=region)
    if shape == "region_positional":
        return lambda: factory(region)
    return lambda: factory()


def _open_session(session_factory: Callable[..., Any], *, region: str) -> Any:
    """Obtain a boto session from whatever callable shape the caller handed in.

    Used by direct :func:`scan_account` callers; the orchestrated path binds
    the credential first via :func:`_bind_session_factory`.
    """
    shape = _opens_session_how(session_factory)
    if shape == "triple":
        # No payload/kind in reach: the caller meant a bare regional builder.
        return session_factory({}, "", region)
    if shape == "region_keyword":
        return session_factory(region=region)
    if shape == "region_positional":
        return session_factory(region)
    return session_factory()


# ---------------------------------------------------------------------------
# Scan (sync boto boundary)
# ---------------------------------------------------------------------------


def scan_account(
    *,
    session_factory: Callable[..., Any],
    region: str,
    services: Optional[tuple[str, ...]] = None,
    tag_filters: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Scan one account+region with boto3. SYNCHRONOUS BY CONTRACT.

    Callers off the event loop (the Celery task) call it directly; the async
    orchestrator pushes it into a worker thread with ``asyncio.to_thread`` so
    a slow Describe* storm never stalls the API.

    Args:
        session_factory: Callable producing a boto session (any recognised
            shape -- see :func:`_open_session`). Built ONCE, before the loop:
            a failure here is FATAL and propagates (bad credentials must not
            masquerade as eight independent service errors).
        region: Target region.
        services: Subset of :data:`SCAN_SERVICES`; ``None`` means all.
        tag_filters: ``{tagKey: tagValue}`` narrowing predicate.

    Returns:
        ``{"rows": [...], "counts": {service: int}, "errors": [...]}`` where
        rows carry ``service/resource_type/cloud_id/name/arn/region/tags``.
    """
    requested = _normalise_services(services)
    filters = _normalise_tag_filters(tag_filters)
    rows: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {}
    errors: List[Dict[str, Any]] = []

    session_bundle = _open_session(session_factory, region=region)

    for service in requested:
        if service not in SCAN_SERVICES:
            errors.append({"service": service, "error": ERROR_UNKNOWN_SERVICE.format(service=service)})
            continue
        collector = _COLLECTORS.get(service)
        if collector is None:  # pragma: no cover - SCAN_SERVICES guards this
            errors.append({"service": service, "error": ERROR_UNKNOWN_SERVICE.format(service=service)})
            continue
        if filters and service in TAG_FILTER_UNSUPPORTED:
            # Fail loud: never pretend a filter was applied when it cannot be.
            errors.append(
                {
                    "service": service,
                    "error": ERROR_TAGS_NOT_EVALUABLE.format(service=service),
                }
            )
            continue
        try:
            collected = collector(session_bundle, region, filters) or []
        except Exception as exc:  # noqa: BLE001 - containment is the POINT
            logger.warning("import_discovery: %s collector failed: %s", service, exc)
            errors.append({"service": service, "error": str(exc)})
            continue
        rows.extend(collected)
        counts[service] = len(collected)

    return {"rows": rows, "counts": counts, "errors": errors}


# ---------------------------------------------------------------------------
# Persistence seams (duck-typed adapter, house style)
# ---------------------------------------------------------------------------


async def _query(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    """Run one statement through whichever driver verb the adapter exposes."""
    runner = getattr(adapter, "execute_command", None) if write else getattr(adapter, "execute_query", None)
    if runner is None:
        runner = getattr(adapter, "execute_query", None) if write else getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _rows(result: Any) -> List[Any]:
    return list(result) if isinstance(result, (list, tuple)) else ([] if result is None else [result])


def _row_map(row: Any, columns: Tuple[str, ...]) -> Dict[str, Any]:
    """Map one driver row onto ``columns`` whatever its shape (house mapper)."""
    if row is None:
        return {column: None for column in columns}
    if isinstance(row, dict):
        return {column: row.get(column) for column in columns}
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return {column: mapping.get(column) for column in columns}
    keys = getattr(row, "keys", None)
    if callable(keys):
        try:
            as_dict = {str(key): row[key] for key in keys()}
            return {column: as_dict.get(column) for column in columns}
        except Exception:  # noqa: BLE001 - fall through to positional handling
            pass
    if isinstance(row, (list, tuple)):
        return {
            column: (row[position] if position < len(row) else None)
            for position, column in enumerate(columns)
        }
    return {column: None for column in columns}


_CREDENTIAL_COLUMNS: Tuple[str, ...] = (
    "id",
    "user_id",
    "project_id",
    "name",
    "provider",
    "kind",
    "is_active",
)

_SELECT_CREDENTIAL_SQL = (
    "SELECT " + ", ".join(_CREDENTIAL_COLUMNS) + " FROM cloud_credentials "
    "WHERE id = %(ref)s AND project_id = %(pid)s"
)

_DISCOVERY_COLUMNS: Tuple[str, ...] = (
    "id",
    "project_id",
    "cloud_account_ref",
    "region",
    "services_requested",
    "tag_filters",
)

_SELECT_SESSION_SQL = (
    "SELECT " + ", ".join(_DISCOVERY_COLUMNS) + " FROM import_sessions WHERE id = %(id)s"
)

_MARK_SCANNING_SQL = (
    "UPDATE import_sessions SET status = 'scanning', updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)

_MARK_FAILED_SQL = (
    "UPDATE import_sessions SET status = 'failed', errors = %(errors)s, "
    "updated_at = %(updated_at)s WHERE id = %(id)s"
)

_MARK_SCANNED_SQL = (
    "UPDATE import_sessions SET status = %(status)s, summary_counts = %(summary_counts)s, "
    "total_resources = %(total_resources)s, errors = %(errors)s, updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)

_CLEAR_INVENTORY_SQL = "DELETE FROM import_inventory WHERE session_id = %(session_id)s"

_INSERT_INVENTORY_SQL = (
    "INSERT INTO import_inventory (id, session_id, service, resource_type, cloud_id, "
    "name, arn, region, tags_json, selected, discovered_at) VALUES (%(id)s, "
    "%(session_id)s, %(service)s, %(resource_type)s, %(cloud_id)s, %(name)s, %(arn)s, "
    "%(region)s, %(tags_json)s, %(selected)s, %(discovered_at)s)"
)


async def resolve_credential(adapter: Any, cloud_account_ref: str, project_id: str) -> dict:
    """Load + vet the ``cloud_credentials`` row an import session pointed at.

    Args:
        adapter: Duck-typed DB adapter.
        cloud_account_ref: ``cloud_credentials.id``.
        project_id: Owning project -- part of the lookup so a credential from
            ANOTHER project can never be reached by guessing an id.

    Returns:
        The credential row as a dict (``id/user_id/project_id/name/provider/kind/is_active``).

    Raises:
        LookupError: no such row in this project.
        ValueError: the row belongs to a provider this importer cannot speak.
        PermissionError: the row exists but is deactivated.
    """
    rows = _rows(
        await _query(
            adapter,
            _SELECT_CREDENTIAL_SQL,
            {"ref": str(cloud_account_ref), "pid": str(project_id)},
        )
    )
    if not rows:
        raise LookupError("cloud credential not found")
    record = _row_map(rows[0], _CREDENTIAL_COLUMNS)
    provider = _text(record.get("provider")).lower()
    if provider and provider != "aws":
        # Checked BEFORE activity: a GCP row is structurally unscannable here,
        # so "inactive" would be the misleading half of the diagnosis.
        raise ValueError(f"cloud credential provider '{provider}' is not supported by the importer")
    if not record.get("is_active"):
        raise PermissionError("cloud credential is inactive")
    return record


async def _mark_failed(adapter: Any, session_id: str, errors: List[Dict[str, Any]]) -> None:
    """Persist the FAILED transition (best effort: never masks the cause)."""
    try:
        await _query(
            adapter,
            _MARK_FAILED_SQL,
            {
                "id": str(session_id),
                "errors": json.dumps(errors, default=str),
                "updated_at": _naive_utc_now(),
            },
            write=True,
        )
    except Exception as exc:  # noqa: BLE001 - the original error outranks this one
        logger.error("import_discovery: could not mark session %s failed: %s", session_id, exc)


async def run_discovery(
    *,
    adapter: Any,
    session_id: str,
    session_factory: Callable[..., Any] = default_session_factory,
    secret_reader: Callable[..., dict] = default_secret_reader,
) -> Dict[str, Any]:
    """Discover one import session's account+region. Shared by router and worker.

    Orchestrates: load the session -> flip to ``scanning`` -> resolve the
    credential -> decrypt its OpenBao secret -> scan in a worker thread ->
    REPLACE the inventory wholesale -> stamp ``scanned`` (or ``failed`` when
    nothing at all came back).

    Credential/secret problems are FATAL: they mark the session ``failed``,
    record the reason and re-raise, because a scan of "whatever we could
    somehow authenticate as" is worse than no scan.

    Returns:
        The refreshed session summary (``id/status/summary_counts/
        total_resources/errors`` plus echoes of region/filters).
    """
    ident = str(session_id)
    rows = _rows(await _query(adapter, _SELECT_SESSION_SQL, {"id": ident}))
    if not rows:
        raise LookupError("import session not found")
    session = _row_map(rows[0], _DISCOVERY_COLUMNS)

    await _query(
        adapter,
        _MARK_SCANNING_SQL,
        {"id": ident, "updated_at": _naive_utc_now()},
        write=True,
    )

    try:
        credential = await resolve_credential(
            adapter,
            str(session.get("cloud_account_ref") or ""),
            str(session.get("project_id") or ""),
        )
        payload = secret_reader(
            str(credential.get("user_id") or ""),
            str(credential.get("name") or ""),
            "aws",
        )
        if not isinstance(payload, dict):
            raise ValueError("cloud credential secret did not decode to an object")
    except Exception as exc:  # noqa: BLE001 - fatal-by-design, but recorded first
        logger.warning("import_discovery: session %s cannot proceed: %s", ident, exc)
        await _mark_failed(adapter, ident, [{"service": None, "error": str(exc)}])
        raise

    region = _text(session.get("region"))
    tag_filters = _normalise_tag_filters(session.get("tag_filters"))
    requested = _normalise_services(session.get("services_requested"))
    builder = _bind_session_factory(
        session_factory,
        payload=payload,
        kind=str(credential.get("kind") or ""),
        region=region,
    )

    try:
        outcome = await asyncio.to_thread(
            scan_account,
            session_factory=builder,
            region=region,
            services=requested,
            tag_filters=tag_filters,
        )
    except Exception as exc:  # noqa: BLE001 - the boto SESSION died: credentials are fatal
        # Per-collector errors are contained inside :func:`scan_account`; a
        # failure escaping it means the session itself could not be opened
        # (dead STS, expired keys), which is the same species of problem as an
        # unresolvable credential: mark FAILED, record why, re-raise. Leaving
        # the row in 'scanning' would strand the operator forever.
        logger.warning("import_discovery: session %s scan aborted: %s", ident, exc)
        await _mark_failed(adapter, ident, [{"service": None, "error": str(exc)}])
        raise

    collected_rows: List[Dict[str, Any]] = list(outcome.get("rows") or [])
    counts: Dict[str, int] = dict(outcome.get("counts") or {})
    errors: List[Dict[str, Any]] = list(outcome.get("errors") or [])

    # Re-scan REPLACES: a stale row from yesterday's topology must not linger
    # in front of the operator as if it were still there.
    await _query(adapter, _CLEAR_INVENTORY_SQL, {"session_id": ident}, write=True)
    for row in collected_rows:
        await _query(
            adapter,
            _INSERT_INVENTORY_SQL,
            {
                "id": str(uuid.uuid4()),
                "session_id": ident,
                "service": _text(row.get("service")),
                "resource_type": _text(row.get("resource_type")),
                "cloud_id": _text(row.get("cloud_id")),
                "name": _text(row.get("name")) or None,
                "arn": row.get("arn") or None,
                "region": _text(row.get("region")) or region,
                "tags_json": json.dumps(row.get("tags") or {}, default=str),
                "selected": False,
                "discovered_at": _naive_utc_now(),
            },
            write=True,
        )

    # Empty counts + real errors => nothing was learned: that is a FAILURE,
    # not an empty success. Counts empty with no errors => genuinely idle
    # account, which stays "scanned".
    status = STATUS_SCANNED
    if not counts and errors:
        status = STATUS_FAILED

    await _query(
        adapter,
        _MARK_SCANNED_SQL,
        {
            "id": ident,
            "status": status,
            "summary_counts": json.dumps(counts, default=str),
            "total_resources": int(sum(counts.values())),
            "errors": json.dumps(errors, default=str),
            "updated_at": _naive_utc_now(),
        },
        write=True,
    )

    return {
        "id": ident,
        "project_id": session.get("project_id"),
        "cloud_account_ref": session.get("cloud_account_ref"),
        "region": region,
        "status": status,
        "services_requested": list(requested),
        "tag_filters": tag_filters,
        "summary_counts": counts,
        "total_resources": int(sum(counts.values())),
        "errors": errors,
    }
