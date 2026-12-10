# SPDX-License-Identifier: MPL-2.0
"""VFY-3.3: the simulated-infrastructure lifecycle — apply → verify → retain → destroy → prove emptiness.

WHAT this module does
---------------------
Once a *simulated* ``tofu apply`` against Floci succeeded, somebody has to prove the
emulator really holds the resources, remember them for a bounded amount of time, take them
down again and ARCHIVE the evidence. This module owns that whole arc:

  1. :func:`record_apply_lifecycle` — after a successful simulated apply: probe every
     resource recorded in ``terraform.tfstate`` against Floci, write a retention descriptor
     (``sim_state.json``) carrying a destruction deadline, archive state/logs/checklists to
     MinIO with their sha256 digests and announce the event.
  2. :func:`run_destroy_lifecycle` — idempotent teardown behind an exclusive claim file:
     snapshot expectations BEFORE the destroy, run ``tofu destroy``, re-probe to prove the
     namespace is empty, archive the post-mortem, close a dedicated ``tofu_runs`` row.
  3. :func:`gc_scan_once` + :func:`start_auto_destroy_scheduler` — bounded retention:
     expired sessions are destroyed automatically, at most one sweep at a time.

WHY it looks like this (design rules)
-------------------------------------
  * HONEST — a checklist item is ``found`` ONLY when a real probe against Floci answered.
    A probe that raised reports ``False`` (plus a warning); nothing is inferred, cached or
    assumed. Emptiness after destroy is proved the same way.
  * BEST EFFORT BELOW THE HTTP LINE — archiving, broadcasting and bookkeeping are each
    individually guarded; a storage outage degrades the descriptor, it never turns a
    completed lifecycle step into an exception.
  * REGION-HONEST PROBES — probes are aimed at the region the workspace DECLARES
    (:func:`derive_workspace_region`), never at a blanket default: a probe pointed at the
    wrong region cannot distinguish "gone" from "somewhere else", and lies about both.
  * IDEMPOTENT TEARDOWN — destruction is claimed via an exclusive-create
    ``destroy.claim`` file, so concurrent API calls and the periodic sweeper cannot race
    into the same ``tofu destroy``.
  * TESTABLE CLOCK — every timestamp flows through :func:`now_utc`, the single seam tests
    freeze. Retention/GC windows come from the environment
    (:data:`RETENTION_HOURS_ENV`, :data:`GC_INTERVAL_ENV`) and are clamped hard.
  * IMPORT-LIGHT — boto3 (verification probes) and APScheduler (the sweeper) are imported
    INSIDE the functions that need them, so importing this module costs nothing and unit
    tests never require either dependency.

Credential note: the only literals here are the well-known Floci/LocalStack dummy pair
``test``/``test`` used to satisfy the AWS SDK's signing requirements. Never real keys.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration / constants
# ---------------------------------------------------------------------------

#: Hours a simulated stack is kept alive before automatic destruction (clamped).
RETENTION_HOURS_ENV = "SIM_RETENTION_HOURS"
#: Default retention window when the env var is absent or nonsense.
RETENTION_DEFAULT_HOURS = 4.0
#: Clamp window — never negative, never longer than a week.
RETENTION_MIN_HOURS = 0.0
RETENTION_MAX_HOURS = 168.0

#: Seconds between automated GC sweeps (clamped).
GC_INTERVAL_ENV = "SIM_GC_INTERVAL_SECONDS"
GC_INTERVAL_DEFAULT_SECONDS = 60
GC_INTERVAL_MIN_SECONDS = 5
GC_INTERVAL_MAX_SECONDS = 3600

#: Retention/lifecycle descriptor living inside the session workspace.
SIM_STATE_FILENAME = "sim_state.json"
#: Exclusive-create marker proving somebody already owns the teardown.
CLAIM_FILENAME = "destroy.claim"
#: Terraform local state file we parse for expectations.
TFSTATE_FILENAME = "terraform.tfstate"
#: Operator input file — highest-precedence source of the deployed region.
TFVARS_FILENAME = "terraform.tfvars"
#: Overrides emitted by the VFY-3.2 transformer — the provider block actually applied.
PROVIDER_OVERRIDES_FILENAME = "provider_overrides.tf"
#: Declared inputs; their ``aws_region`` default documents the intended region.
VARIABLES_FILENAME = "variables.tf"
#: Descriptor schema revision (bumped on incompatible shape changes).
SCHEMA_VERSION = 1
#: Sandbox root swept by the GC (mirrors TofuRunner's default).
DEFAULT_WORKSPACE_ROOT = "/workspace/sandboxes"
#: Static Floci credentials — the emulator accepts anything; SDK demands SOMETHING.
_EMULATOR_ACCESS_KEY = "test"
_EMULATOR_SECRET_KEY = "test"
#: Region used for probes when the caller does not say otherwise.
DEFAULT_REGION = "us-east-1"
#: Identifier of the scheduled GC job (keeps restarts idempotent).
SCHEDULER_JOB_ID = "sim-auto-destroy"
#: Sentinel meaning "import the production collaborator lazily".
_AUTO = "AUTO"

#: ``Destroy complete! Resources:  3 destroyed.`` — the only count we trust.
_RESOURCES_DESTROYED_RE = re.compile(r"Destroy complete!.*?Resources:\s*(\d+)\s+destroyed", re.DOTALL)


# ---------------------------------------------------------------------------
# Clock + configuration readers
# ---------------------------------------------------------------------------


def now_utc() -> datetime:
    """Current time as a tz-aware UTC datetime. THE clock seam for the whole module."""
    return datetime.now(timezone.utc)


def _clamp(value: float, low: float, high: float) -> float:
    """Clamp ``value`` into ``[low, high]`` (NaN-safe: NaN collapses to ``low``)."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return low
    if num != num:  # NaN
        return low
    return max(low, min(high, num))


def retention_hours() -> float:
    """Retention window from the environment: invalid → default, always clamped."""
    raw = str(os.environ.get(RETENTION_HOURS_ENV) or "").strip()
    if not raw:
        return RETENTION_DEFAULT_HOURS
    try:
        hours = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %.1fh", RETENTION_HOURS_ENV, raw, RETENTION_DEFAULT_HOURS)
        return RETENTION_DEFAULT_HOURS
    return _clamp(hours, RETENTION_MIN_HOURS, RETENTION_MAX_HOURS)


def gc_interval_seconds() -> int:
    """Sweep cadence from the environment: invalid → default, always clamped."""
    raw = str(os.environ.get(GC_INTERVAL_ENV) or "").strip()
    if not raw:
        return GC_INTERVAL_DEFAULT_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not a number; using %ds",
            GC_INTERVAL_ENV,
            raw,
            GC_INTERVAL_DEFAULT_SECONDS,
        )
        return GC_INTERVAL_DEFAULT_SECONDS
    return int(round(_clamp(seconds, GC_INTERVAL_MIN_SECONDS, GC_INTERVAL_MAX_SECONDS)))


def compute_deadline(applied_at: datetime, hours: float) -> datetime:
    """Deadline = ``applied_at`` + ``hours`` (timezone-preserving arithmetic)."""
    return applied_at + timedelta(hours=float(hours))


def _iso(moment: Optional[datetime]) -> Optional[str]:
    """ISO-8601 rendering used everywhere in descriptors (``None`` passthrough)."""
    return moment.isoformat() if isinstance(moment, datetime) else None


def _parse_iso(raw: Any) -> Optional[datetime]:
    """Inverse of :func:`_iso`; ``None`` for anything unparsable (naive ⇒ assume UTC)."""
    if isinstance(raw, datetime):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# ---------------------------------------------------------------------------
# State document
# ---------------------------------------------------------------------------


def read_state(ws_dir: Any) -> Optional[Dict[str, Any]]:
    """Read ``sim_state.json`` from a workspace; ``None`` when absent/corrupt/not-an-object."""
    path = Path(ws_dir) / SIM_STATE_FILENAME
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("sim lifecycle: unreadable %s: %s", path, exc)
        return None
    return loaded if isinstance(loaded, dict) else None


def write_state(ws_dir: Any, state: Dict[str, Any]) -> None:
    """Atomically persist the descriptor (temporary file + :func:`os.replace`)."""
    root = Path(ws_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = root / SIM_STATE_FILENAME
    tmp = root / f"{SIM_STATE_FILENAME}.tmp"
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _stamp() -> str:
    """UTC ``YYYYmmdd-HHMMSS`` + random suffix: sortable, collision-resistant filenames."""
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:6]


# ---------------------------------------------------------------------------
# Expectations extracted from terraform state
# ---------------------------------------------------------------------------

#: type -> (attribute consulted first, probe key). Later keys are fallbacks.
_EXPECTATION_RULES: Dict[str, tuple] = {
    "aws_s3_bucket": (("bucket",), "s3"),
    "aws_dynamodb_table": (("name",), "dynamodb"),
    "aws_sqs_queue": (("name",), "sqs"),
    "aws_sns_topic": (("name", "topic_arn", "arn"), "sns"),
    "aws_ssm_parameter": (("name",), "ssm"),
}


def expected_from_state(ws_dir: Any) -> List[Dict[str, Any]]:
    """Derive the probe expectations from the LOCAL terraform state of a workspace.

    One entry per resource INSTANCE: ``{'address', 'type', 'name', 'expected', 'probe'}``.
    Types without a known identity mapping are reported with ``expected=''`` and
    ``probe=None`` so the verifier can call them *derived* instead of pretending to check
    them. Missing/corrupt state yields ``[]`` — an honest "nothing to verify".
    """
    path = Path(ws_dir) / TFSTATE_FILENAME
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logger.warning("sim lifecycle: unreadable %s: %s", path, exc)
        return []
    if not isinstance(state, dict):
        return []

    out: List[Dict[str, Any]] = []
    resources = state.get("resources")
    if not isinstance(resources, list):
        return []
    for block in resources:
        if not isinstance(block, dict):
            continue
        rtype = str(block.get("type") or "")
        rname = str(block.get("name") or "")
        if not rtype or not rname:
            continue
        address = f"{rtype}.{rname}"
        attrs_rules, probe = _EXPECTATION_RULES.get(rtype, ((), None))
        for instance in block.get("instances") or []:
            attrs = (instance or {}).get("attributes") if isinstance(instance, dict) else None
            if not isinstance(attrs, dict):
                attrs = {}
            expected = ""
            for attr in attrs_rules:
                value = attrs.get(attr)
                if value:
                    expected = str(value)
                    break
            out.append(
                {
                    "address": address,
                    "type": rtype,
                    "name": rname,
                    "expected": expected,
                    "probe": probe if expected else None,
                }
            )
    out.sort(key=lambda item: (item["address"], item["expected"]))
    return out


# ---------------------------------------------------------------------------
# Region derivation (what the workspace REALLY deploys into)
# ---------------------------------------------------------------------------

#: ``aws_region = "eu-west-1"`` (quoted or bare token) as written in a ``*.tfvars`` file.
_TFVAR_AWS_REGION_RE = re.compile(
    r'^[ \t]*"?aws_region"?[ \t]*=[ \t]*(?:"([^"\n]*)"|(\S+))[ \t]*(?:#.*)?$',
    re.MULTILINE,
)
#: An ACTIVE ``region = "us-west-2"`` assignment. Comment LINES are stripped beforehand,
#: so a superseded provider block (commented out by the VFY-3.2 transformer) can never
#: masquerade as the setting that was really applied.
_ACTIVE_REGION_ASSIGNMENT_RE = re.compile(r'^[ \t]*region[ \t]*=[ \t]*"([^"\n]*)"', re.MULTILINE)
#: Body of a ``variable "aws_region" { ... }`` block (machine-written stacks nest nothing).
_VARIABLE_AWS_REGION_RE = re.compile(r'variable[ \t]+"aws_region"[ \t]*\{(.*?)\}', re.DOTALL)
#: ``default = "us-west-2"`` (quoted or bare) inside such a block.
_VARIABLE_DEFAULT_RE = re.compile(r'\bdefault[ \t]*=[ \t]*(?:"([^"\n]*)"|(\S+))')
#: Shape of a legal AWS region NAME (``us-east-1``, ``eu-west-2``, ``us-gov-west-1``...).
_REGION_TOKEN_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$", re.IGNORECASE)


def _usable_region(candidate: Any) -> str:
    """Normalized region token, or ``""`` when the candidate is plainly not one.

    Anything that is not a plausible region NAME — an unresolved ``${...}``
    interpolation, an empty quote, prose — is discarded so the caller falls through to
    the next source instead of probing a nonsense region.
    """
    value = str(candidate or "").strip()
    return value if _REGION_TOKEN_RE.match(value) else ""


def _without_comment_lines(text: str) -> str:
    """Same text minus ``#`` comment lines (interior block spans are out of scope)."""
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def _group_value(match: Any) -> str:
    """First non-empty capture group of ``match`` (quoted-or-bare alternation aware)."""
    for group in match.groups():
        if group:
            return str(group)
    return ""


def _region_from_tfvars(text: str) -> str:
    """``aws_region`` declared in ``terraform.tfvars`` — the strongest signal."""
    match = _TFVAR_AWS_REGION_RE.search(text or "")
    return _usable_region(_group_value(match)) if match else ""


def _region_from_provider_overrides(text: str) -> str:
    """The ``region = "..."`` of the provider configuration that was APPLIED."""
    match = _ACTIVE_REGION_ASSIGNMENT_RE.search(_without_comment_lines(text or ""))
    return _usable_region(match.group(1)) if match else ""


def _region_from_variables(text: str) -> str:
    """``default`` of a declared ``variable "aws_region"`` block."""
    block = _VARIABLE_AWS_REGION_RE.search(text or "")
    if not block:
        return ""
    match = _VARIABLE_DEFAULT_RE.search(block.group(1))
    return _usable_region(_group_value(match)) if match else ""


def derive_workspace_region(ws_dir: Any) -> str:
    """The region a workspace actually deploys into — the honest target for probes.

    WHY this exists: probing a stack anywhere OTHER than where it was created reports
    genuinely-present resources as MISSING (live evidence 2026-12-09, session
    ``0dbe74d5``: nine ``us-west-2`` resources verified blind against ``us-east-1``).

    Precedence — the first USABLE value wins, and nothing is invented past it:

      1. ``terraform.tfvars`` ``aws_region`` (explicit operator input),
      2. ``provider_overrides.tf`` active ``region = "..."`` (what tofu really applied),
      3. ``variables.tf`` ``aws_region`` block ``default``,
      4. :data:`DEFAULT_REGION`.

    Absent/unreadable files degrade to the NEXT source and ultimately to
    :data:`DEFAULT_REGION`; this function never raises.
    """
    root = Path(ws_dir)
    sources = (
        (TFVARS_FILENAME, _region_from_tfvars),
        (PROVIDER_OVERRIDES_FILENAME, _region_from_provider_overrides),
        (VARIABLES_FILENAME, _region_from_variables),
    )
    for filename, derive in sources:
        try:
            text = (root / filename).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue  # absent or unreadable: fall through to the next source
        region = derive(text)
        if region:
            logger.debug("sim verify: region %r sourced from %s", region, filename)
            return region
    logger.debug("sim verify: no region declared under %s -> %s", ws_dir, DEFAULT_REGION)
    return DEFAULT_REGION


# ---------------------------------------------------------------------------
# Verification probes (real calls against Floci, lazily built)
# ---------------------------------------------------------------------------


def build_probers(endpoint: str, region: str = DEFAULT_REGION) -> Dict[str, Callable[[str], bool]]:
    """Construct one boto3 client per emulated service and return probe callables.

    Client CONSTRUCTION performs no network IO; every probe swallows every exception and
    answers ``False`` (a failed probe is never promoted to "found"). boto3 is imported
    here — nowhere else — so the module stays importable without it.
    """
    import boto3  # lazy: unit tests never need the AWS SDK

    ep = str(endpoint or "").strip().rstrip("/")
    reg = str(region or DEFAULT_REGION)

    def _client(service: str) -> Any:
        return boto3.client(
            service,
            endpoint_url=ep,
            region_name=reg,
            aws_access_key_id=_EMULATOR_ACCESS_KEY,
            aws_secret_access_key=_EMULATOR_SECRET_KEY,
        )

    s3 = _client("s3")
    dynamodb = _client("dynamodb")
    sqs = _client("sqs")
    sns = _client("sns")
    ssm = _client("ssm")

    def _head_bucket(name: str) -> bool:
        try:
            s3.head_bucket(Bucket=name)
            return True
        except Exception as exc:  # noqa: BLE001 - any failure simply means "not found"
            logger.warning("sim verify: s3 head_bucket(%s) failed: %s", name, exc)
            return False

    def _describe_table(name: str) -> bool:
        try:
            dynamodb.describe_table(TableName=name)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("sim verify: dynamodb describe_table(%s) failed: %s", name, exc)
            return False

    def _queue_exists(name: str) -> bool:
        try:
            sqs.get_queue_url(QueueName=name)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("sim verify: sqs get_queue_url(%s) failed: %s", name, exc)
            return False

    def _topic_exists(name: str) -> bool:
        # Works for BOTH expectation flavours (bare topic name or full ARN): the ARN is
        # compared on its trailing segments, so neither the colon nor the slash spelling
        # of the account/topic boundary can hide a genuine hit.
        wanted = str(name or "").strip().lstrip("/")
        if not wanted:
            return False
        try:
            paginator = sns.get_paginator("list_topics")
            for page in paginator.paginate():
                for topic in page.get("Topics", []) or []:
                    arn = str(topic.get("TopicArn") or "")
                    if not arn:
                        continue
                    if arn == wanted or arn.endswith("/" + wanted):
                        return True
                    if arn.rsplit(":", 1)[-1] == wanted:
                        return True
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("sim verify: sns list_topics failed: %s", exc)
            return False

    def _parameter_exists(name: str) -> bool:
        try:
            ssm.get_parameter(Name=name)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("sim verify: ssm get_parameter(%s) failed: %s", name, exc)
            return False

    return {
        "s3": _head_bucket,
        "dynamodb": _describe_table,
        "sqs": _queue_exists,
        "sns": _topic_exists,
        "ssm": _parameter_exists,
    }


def _effective_region(
    region: Optional[str], probers: Optional[Dict[str, Callable]], ws_dir: Any
) -> str:
    """Which region the PROBES should target: explicit caller value, else the workspace's.

    Returns ``""`` when caller-supplied ``probers`` make the question MOOT — their
    bindings belong to whoever brought them — so no filesystem sniffing is wasted.
    """
    given = str(region or "").strip()
    if given:
        return given
    if probers is not None:
        return ""
    return derive_workspace_region(ws_dir)


def _resolve_probers(
    endpoint: Optional[str],
    probers: Optional[Dict[str, Callable]],
    region: Optional[str] = None,
    ws_dir: Any = None,
) -> tuple:
    """Pick the effective ``(endpoint, probers)`` pair, building probes when needed.

    Endpoint falls back to the configured Floci default; the region honours
    :func:`_effective_region` (caller value → workspace-derived →
    :data:`DEFAULT_REGION`) and is IGNORED when the caller supplies its own ``probers``.
    """
    ep = str(endpoint or "").strip()
    if not ep:
        from services import sim_profiles  # lazy: config chain only when actually probing

        ep = sim_profiles.default_endpoint()
    if probers is None:
        reg = str(region or "").strip()
        if not reg:
            reg = derive_workspace_region(ws_dir) if ws_dir is not None else DEFAULT_REGION
        probers = build_probers(ep, reg)
    return ep, probers


def _expectations_from_saved_verify(state: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Rebuild probe expectations from the checklist stored in a state document."""
    verify = (state or {}).get("verify") or {}
    items = verify.get("items") if isinstance(verify, dict) else None
    if not isinstance(items, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        address = str(item.get("resource") or "")
        expected = str(item.get("expected") or "")
        rtype = address.split(".", 1)[0] if "." in address else ""
        out.append(
            {
                "address": address,
                "type": rtype,
                "name": address.split(".", 1)[1] if "." in address else "",
                "expected": expected,
                "probe": _probe_for_type(rtype) if expected else None,
            }
        )
    return out


def _probe_for_type(resource_type: str) -> Optional[str]:
    """Reverse-lookup the probe key of a resource address/type (``None`` when derived)."""
    _attrs, probe = _EXPECTATION_RULES.get(str(resource_type or ""), ((), None))
    return probe


def verify_checklist(
    ws_dir: Any,
    endpoint: Optional[str] = None,
    probers: Optional[Dict[str, Callable]] = None,
    region: Optional[str] = None,
) -> Dict[str, Any]:
    """Probe every resource in the workspace state against Floci; report findings honestly.

    ``region`` pins where the probes LOOK; left unset it is DERIVED FROM THE WORKSPACE,
    because a probe aimed at the wrong region cannot tell "absent" from "elsewhere".
    """
    reg = _effective_region(region, probers, ws_dir)
    ep, probes = _resolve_probers(endpoint, probers, reg, ws_dir)
    expectations = expected_from_state(ws_dir)

    items: List[Dict[str, Any]] = []
    for exp in expectations:
        probe = exp.get("probe")
        if not probe:
            items.append(
                {
                    "resource": exp.get("address"),
                    "expected": "",
                    "found": None,
                    "note": "derived configuration resource (no independent identity)",
                }
            )
            continue
        fn = probes.get(probe)
        found = bool(fn(exp.get("expected"))) if fn is not None else False
        if fn is None:
            logger.warning("sim verify: no prober for %s (%s)", probe, exp.get("address"))
        items.append({"resource": exp.get("address"), "expected": exp.get("expected"), "found": found})

    probeable = [i for i in items if i.get("found") is not None]
    found_count = sum(1 for i in probeable if i["found"] is True)
    result = {
        "schema_version": SCHEMA_VERSION,
        "checked_at": _iso(now_utc()),
        "endpoint": ep,
        "items": items,
        "total": len(items),
        "found_count": found_count,
        "missing_count": len(probeable) - found_count,
        "all_found": all(i["found"] is True for i in probeable),
    }
    logger.info(
        "sim verify: %s region=%s -> total=%d found=%d missing=%d all_found=%s",
        ws_dir,
        reg or "-",
        result["total"],
        found_count,
        result["missing_count"],
        result["all_found"],
    )
    return result


def verify_absence(
    ws_dir: Any,
    expectations: Optional[List[Dict[str, Any]]] = None,
    endpoint: Optional[str] = None,
    probers: Optional[Dict[str, Callable]] = None,
    region: Optional[str] = None,
) -> Dict[str, Any]:
    """Re-probe PRE-destroy expectations after teardown; ``present=True`` is the FAILURE.

    ``expectations`` defaults to the checklist persisted in ``sim_state.json`` (the
    post-apply verification already recorded what SHOULD exist), so a caller that lost its
    in-memory snapshot can still ask "is anything left?".

    Shares the prober factory with :func:`verify_checklist`, hence the SAME region rule:
    ``region`` when given, otherwise the workspace-derived region — proving emptiness in
    the wrong region would declare a false SUCCESS.
    """
    if not expectations:
        expectations = _expectations_from_saved_verify(read_state(ws_dir))
    reg = _effective_region(region, probers, ws_dir)
    ep, probes = _resolve_probers(endpoint, probers, reg, ws_dir)
    items: List[Dict[str, Any]] = []
    for exp in expectations or []:
        probe = exp.get("probe")
        expected = exp.get("expected")
        if not probe or not expected:
            continue  # derived resources leave no trace worth probing
        fn = probes.get(probe)
        present = bool(fn(expected)) if fn is not None else False
        if fn is None:
            logger.warning("sim absence: no prober for %s (%s)", probe, exp.get("address"))
        items.append({"resource": exp.get("address"), "expected": expected, "present": present})

    remaining = sum(1 for i in items if i["present"] is True)
    result = {
        "checked_at": _iso(now_utc()),
        "endpoint": ep,
        "items": items,
        "total": len(items),
        "remaining_count": remaining,
        "all_gone": remaining == 0,
    }
    logger.info(
        "sim absence: %s region=%s -> total=%d remaining=%d all_gone=%s",
        ws_dir,
        reg or "-",
        result["total"],
        remaining,
        result["all_gone"],
    )
    return result


# ---------------------------------------------------------------------------
# Archiving (MinIO + tofu_artifacts rows) — strictly best effort
# ---------------------------------------------------------------------------


def _auto_persister() -> Any:
    """Lazy production artifact persister (``None`` when the storage stack is absent)."""
    try:
        from modules.artifact_store.artifact_persister import artifact_persister

        return artifact_persister
    except Exception as exc:  # noqa: BLE001 - storage may legitimately be unconfigured
        logger.warning("artifact persister unavailable (non-fatal): %s", exc)
        return None


def _auto_repo() -> Any:
    """Lazy production tofu repository (``None`` when the database is unreachable)."""
    try:
        from repositories.tofu_repository import get_tofu_repository

        return get_tofu_repository()
    except Exception as exc:  # noqa: BLE001 - bookkeeping is optional
        logger.warning("tofu repository unavailable (non-fatal): %s", exc)
        return None


async def _archive_object(
    session_id: str,
    run_id: Optional[str],
    ws_dir: Any,
    *,
    kind: str,
    filename: str,
    data: bytes,
    content_type: str,
    description: str,
    persister: Any,
    repo: Any,
) -> Optional[Dict[str, Any]]:
    """Upload one lifecycle artefact and bind it to ``run_id``; ``None`` on any failure.

    ``ws_dir`` is carried for provenance/logging only — ``data`` is the authoritative
    payload (callers read it once, so state and archived bytes can never disagree).
    ``artifact_type`` maps onto the persister's vocabulary (``log`` stays ``log``,
    everything else is an ``output`` blob); the ``tofu_artifacts.kind`` keeps the richer
    value so the DB stays queryable by kind.
    """
    if not data:
        logger.debug("sim lifecycle: refusing to archive empty payload %s", filename)
        return None
    digest = hashlib.sha256(data).hexdigest()
    artifact_type = "log" if kind == "log" else "output"
    try:
        res = await persister.upload_artifact(
            session_id=session_id,
            iteration_num=1,
            artifact_type=artifact_type,
            filename=filename,
            content=data,
            content_type=content_type,
            metadata={"description": description, "kind": kind, "source_workspace": str(ws_dir)},
        )
    except Exception as exc:  # noqa: BLE001 - archival is best effort by definition
        logger.warning("sim lifecycle: upload of %s failed (non-fatal): %s", filename, exc)
        return None
    minio_key = (res or {}).get("storage_path")
    if not minio_key:
        logger.warning("sim lifecycle: upload of %s returned no storage_path", filename)
        return None
    if run_id and repo is not None:
        try:
            repo.add_artifact(run_id, kind, minio_key, size=len(data), sha256=digest)
        except Exception as exc:  # noqa: BLE001 - the object exists; only the link is lost
            logger.warning(
                "sim lifecycle: artifact row for %s failed (non-fatal): %s", filename, exc
            )
    return {"kind": kind, "minio_key": minio_key, "size": len(data), "sha256": digest}


# ---------------------------------------------------------------------------
# Post-apply recording
# ---------------------------------------------------------------------------


def release_stale_claim(ws_dir: Any, session_id: str = "") -> bool:
    """Remove a leftover ``destroy.claim``; ``True`` when one was actually deleted.

    A NEW apply supersedes the previous teardown: without this the claim of an earlier
    cycle would block every future destroy of the same sandbox forever (the workspace is
    reused across iterations). Called by :func:`record_apply_lifecycle` only.
    """
    path = Path(ws_dir) / CLAIM_FILENAME
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("sim lifecycle: cannot clear stale claim in %s: %s", ws_dir, exc)
        return False
    logger.info("sim lifecycle: cleared stale destroy claim for session %s", session_id or ws_dir)
    return True


async def record_apply_lifecycle(
    session_id: str,
    ws_dir: str,
    run_id: Optional[str],
    apply_result: Dict[str, Any],
    *,
    endpoint: Optional[str] = None,
    broadcaster: Any = None,
    retention_override: Optional[float] = None,
    persister: Any = _AUTO,
    repo: Any = _AUTO,
    checklist: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Record a successful simulated apply: verify, schedule destruction, archive, announce.

    Every step is independently guarded — a broken probe, storage outage or broadcast
    hiccup degrades the returned descriptor instead of raising, because the APPLY ITSELF
    already succeeded and must not be blamed for our bookkeeping.

    ``checklist`` lets a caller that ALREADY ran the verification pass (the G4
    sandbox gate, F7.6) hand its result in: re-probing the same freshly applied
    sandbox twice would be waste, not rigour. ``None`` (default) keeps the historic
    behaviour of verifying here.
    """
    # NB: the override parameter is deliberately NOT named ``retention_hours`` — that
    # would shadow the module-level :func:`retention_hours` reader inside this frame.
    hours = float(retention_override) if retention_override is not None else retention_hours()
    applied_at = now_utc()
    deadline = compute_deadline(applied_at, hours)

    if persister is _AUTO:
        persister = _auto_persister()
    if repo is _AUTO:
        repo = _auto_repo()

    # 2) honest verification against Floci (probers may fail soft -> found False).
    verified: Dict[str, Any] = {}
    if checklist is not None:
        verified = checklist
    else:
        try:
            verified = verify_checklist(ws_dir, endpoint)
        except Exception as exc:  # noqa: BLE001 - verification must never mask the apply
            logger.warning("sim lifecycle: verification failed for %s (non-fatal): %s", session_id, exc)

    # A fresh apply supersedes any earlier teardown claim (sandboxes are reused).
    release_stale_claim(ws_dir, session_id)

    state: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "status": "retained",
        "applied_at": _iso(applied_at),
        "retention_hours": hours,
        "destroy_due_at": _iso(deadline),
        "verify": verified,
        "artifacts": [],
        "destroy": None,
    }
    try:
        write_state(ws_dir, state)
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: cannot write state for %s (non-fatal): %s", session_id, exc)

    # 4) archive the evidence (each artefact guarded on its own).
    stamp = _stamp()
    archives: List[tuple] = []
    try:
        state_bytes = (Path(ws_dir) / TFSTATE_FILENAME).read_bytes()
        archives.append(("state", f"sim-state-{stamp}.json", state_bytes, "application/json",
                         f"Floci simulated-apply terraform state ({session_id})"))
    except OSError as exc:
        logger.warning("sim lifecycle: state file unreadable for %s: %s", session_id, exc)
    try:
        log_text = str((apply_result or {}).get("stdout_tail") or "")
        archives.append(("log", f"sim-apply-log-{stamp}.txt", log_text.encode("utf-8"),
                         "text/plain", f"Floci simulated-apply stdout tail ({session_id})"))
    except Exception as exc:  # noqa: BLE001 - absurd, but the guard is uniform
        logger.warning("sim lifecycle: apply log encoding failed: %s", exc)
    try:
        checklist_bytes = json.dumps(verified, indent=2, sort_keys=True, default=str).encode("utf-8")
        archives.append(("log", f"sim-verify-{stamp}.json", checklist_bytes, "application/json",
                         f"Floci simulated-apply verification checklist ({session_id})"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: checklist serialization failed: %s", exc)

    for kind, filename, data, ctype, description in archives:
        try:
            entry = await _archive_object(
                session_id,
                run_id,
                ws_dir,
                kind=kind,
                filename=filename,
                data=data,
                content_type=ctype,
                description=description,
                persister=persister,
                repo=repo,
            )
        except Exception as exc:  # noqa: BLE001 - paranoia: the loop must survive
            logger.warning("sim lifecycle: archiving %s blew up (non-fatal): %s", filename, exc)
            entry = None
        if entry:
            state["artifacts"].append(entry)

    try:
        write_state(ws_dir, state)
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: cannot rewrite state for %s (non-fatal): %s", session_id, exc)

    # 5) announcement (the UI learns the deadline without polling).
    try:
        if broadcaster is not None and hasattr(broadcaster, "broadcast_sim_update"):
            broadcaster.broadcast_sim_update(
                session_id,
                {
                    "event": "sim_apply_recorded",
                    "due": state.get("destroy_due_at"),
                    "verify": {
                        "total": verified.get("total"),
                        "found_count": verified.get("found_count"),
                        "all_found": verified.get("all_found"),
                    },
                },
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: sim_apply_recorded broadcast failed (non-fatal): %s", exc)

    logger.info(
        "sim lifecycle: session %s retained until %s (artifacts=%d, all_found=%s)",
        session_id,
        state.get("destroy_due_at"),
        len(state["artifacts"]),
        verified.get("all_found"),
    )
    return state


# ---------------------------------------------------------------------------
# Destruction
# ---------------------------------------------------------------------------


def claim_destroy(ws_dir: Any) -> bool:
    """Exclusively claim the teardown of ``ws_dir``; ``True`` only for the winner.

    The claim is a plain file created with ``O_EXCL`` — atomic on every POSIX filesystem
    we deploy on, needs no locking daemon and survives process crashes (a crashed
    destroyer leaves the claim behind deliberately: nobody wants a sweeper hammering a
    half-broken teardown forever).
    """
    path = Path(ws_dir) / CLAIM_FILENAME
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        logger.info("sim lifecycle: destroy already claimed in %s", ws_dir)
        return False
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            return False
        logger.warning("sim lifecycle: cannot claim destroy in %s: %s", ws_dir, exc)
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{_iso(now_utc())}\n{uuid.uuid4().hex}\n")
    except OSError as exc:
        logger.warning("sim lifecycle: cannot annotate destroy claim in %s: %s", ws_dir, exc)
    return True


def _stage_fields(result: Any) -> Dict[str, Any]:
    """Normalize a ``StageResult`` (or stand-in) into the fields we persist."""
    def _pick(name: str, default: Any) -> Any:
        value = getattr(result, name, None)
        if value is None and isinstance(result, dict):
            value = result.get(name)
        return default if value is None else value

    return {
        "ok": bool(_pick("ok", False)),
        "exit_code": _pick("exit_code", None),
        "duration_ms": _pick("duration_ms", None),
        "stdout_tail": str(_pick("stdout_tail", "") or ""),
    }


def _resources_destroyed(stdout_tail: str) -> Optional[int]:
    """Extract the destroy counter from tofu's own summary line (``None`` when absent)."""
    match = _RESOURCES_DESTROYED_RE.search(stdout_tail or "")
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):  # pragma: no cover - regex guarantees digits
        return None


class SimpleNamespaceLike:  # pragma: no cover - trivial carrier for exceptional destroys
    """Tiny stand-in shaped like :class:`~services.tofu_runner.StageResult`."""

    __slots__ = ("ok", "exit_code", "duration_ms", "stdout_tail")

    def __init__(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


def _destroy_metric_outcome(descriptor: Any) -> str:
    """Map a destroy descriptor onto the ``sim_destroy_total`` outcome label."""
    if not isinstance(descriptor, dict):
        return "failure"
    if descriptor.get("already_destroyed") is True:
        return "skipped"
    status = str(descriptor.get("status") or "")
    if status == "destroy_in_progress":
        return "in_progress"
    if status == "destroyed" or descriptor.get("ok") is True:
        return "success"
    return "failure"


async def run_destroy_lifecycle(
    session_id: str,
    runner: Any,
    ws_dir: str,
    *,
    endpoint: Optional[str] = None,
    broadcaster: Any = None,
    reason: str = "manual",
    persister: Any = _AUTO,
    repo: Any = _AUTO,
) -> Dict[str, Any]:
    """VFY-4.2 metrics wrapper around :func:`_run_destroy_lifecycle_impl`.

    Every teardown funnel (manual ``/sim-destroy`` API, the auto-destroy
    scheduler and GC scans) passes through here, so one counter covers them
    all: ``sim_destroy_total{outcome}``.
    """
    descriptor = await _run_destroy_lifecycle_impl(
        session_id,
        runner,
        ws_dir,
        endpoint=endpoint,
        broadcaster=broadcaster,
        reason=reason,
        persister=persister,
        repo=repo,
    )
    try:
        from utils.metrics import record_sim_destroy

        record_sim_destroy(_destroy_metric_outcome(descriptor))
    except Exception:  # pragma: no cover - metrics must never bite
        logger.debug("sim destroy metric recording failed", exc_info=True)
    return descriptor


async def _run_destroy_lifecycle_impl(
    session_id: str,
    runner: Any,
    ws_dir: str,
    *,
    endpoint: Optional[str] = None,
    broadcaster: Any = None,
    reason: str = "manual",
    persister: Any = _AUTO,
    repo: Any = _AUTO,
) -> Dict[str, Any]:
    """Idempotently destroy a retained simulated stack and PROVE the namespace is empty.

    Concurrency story: the second caller loses the :func:`claim_destroy` race and receives
    ``status='destroy_in_progress'`` without touching the runner. Failure story: a failing
    ``tofu destroy`` records ``status='destroy_failed'`` and KEEPS the claim, so the
    automatic sweeper will not hammer it — a human re-drives the teardown through the API
    (which then answers ``already_destroyed: False`` with the persisted failure).
    """
    state = read_state(ws_dir)
    if state and state.get("status") == "destroyed":
        logger.info("sim lifecycle: session %s already destroyed", session_id)
        return {"session_id": session_id, "already_destroyed": True, **(state.get("destroy") or {})}

    if not claim_destroy(ws_dir):
        return {"session_id": session_id, "already_destroyed": False, "status": "destroy_in_progress"}

    if persister is _AUTO:
        persister = _auto_persister()
    if repo is _AUTO:
        repo = _auto_repo()

    # 3) expectations MUST be snapshotted before the destroy erases the state file.
    expectations = expected_from_state(ws_dir)

    # 4) the destroy itself (a raising runner degrades into an honest failed result).
    try:
        result = await runner.run(session_id, "destroy", attempt=1)
    except Exception as exc:  # noqa: BLE001 - teardown reporting must not explode
        logger.warning("sim lifecycle: destroy runner raised for %s: %s", session_id, exc)
        result = SimpleNamespaceLike(ok=False, exit_code=None, duration_ms=None, stdout_tail=str(exc))
    fields = _stage_fields(result)

    # 5) emptiness proof — re-probe what USED to exist.
    try:
        absence = verify_absence(ws_dir, expectations, endpoint)
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: absence verification failed for %s: %s", session_id, exc)
        absence = {
            "checked_at": _iso(now_utc()),
            "endpoint": endpoint,
            "items": [],
            "total": 0,
            "remaining_count": 0,
            "all_gone": False,
            "error": str(exc),
        }

    # 6) archive against a DEDICATED destroy run row (guards all round).
    artifacts: List[Dict[str, Any]] = []
    destroy_run_id: Optional[str] = None
    try:
        if repo is not None:
            row = repo.create_run(session_id, stage="destroy", attempt=1, status="running")
            destroy_run_id = (row or {}).get("id")
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: destroy run row creation failed (non-fatal): %s", exc)

    stamp = _stamp()
    planned: List[tuple] = [
        ("log", f"sim-destroy-log-{stamp}.txt", fields["stdout_tail"].encode("utf-8"),
         "text/plain", f"Floci simulated-destroy stdout tail ({session_id})"),
    ]
    try:
        post_state = (Path(ws_dir) / TFSTATE_FILENAME).read_bytes()
        planned.append(("state", f"sim-state-post-destroy-{stamp}.json", post_state,
                        "application/json", f"Post-destroy terraform state ({session_id})"))
    except OSError as exc:
        logger.warning("sim lifecycle: post-destroy state unreadable for %s: %s", session_id, exc)
    try:
        planned.append(("log", f"sim-verify-absence-{stamp}.json",
                        json.dumps(absence, indent=2, sort_keys=True, default=str).encode("utf-8"),
                        "application/json", f"Post-destroy emptiness proof ({session_id})"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: absence serialization failed: %s", exc)

    for kind, filename, data, ctype, description in planned:
        try:
            entry = await _archive_object(
                session_id,
                destroy_run_id,
                ws_dir,
                kind=kind,
                filename=filename,
                data=data,
                content_type=ctype,
                description=description,
                persister=persister,
                repo=repo,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("sim lifecycle: archiving %s blew up (non-fatal): %s", filename, exc)
            entry = None
        if entry:
            artifacts.append(entry)

    if destroy_run_id and repo is not None:
        try:
            repo.finish_run(
                destroy_run_id,
                status="success" if fields["ok"] else "failed",
                exit_code=fields["exit_code"],
                duration_ms=fields["duration_ms"],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("sim lifecycle: closing destroy run row failed (non-fatal): %s", exc)

    # 7) persist the verdict.
    destroyed_at = now_utc()
    destroy_doc = {
        "ok": fields["ok"],
        "exit_code": fields["exit_code"],
        "duration_ms": fields["duration_ms"],
        "reason": reason,
        "resources_destroyed": _resources_destroyed(fields["stdout_tail"]),
        "absence": absence,
        "artifacts": artifacts,
    }
    updated = dict(state or {})
    updated.update(
        {
            "schema_version": SCHEMA_VERSION,
            "session_id": session_id,
            # A failed destroy keeps the claim and is retriable BY HAND, never by cron.
            "status": "destroyed" if fields["ok"] else "destroy_failed",
            "destroyed_at": _iso(destroyed_at),
            "destroy": destroy_doc,
        }
    )
    try:
        write_state(ws_dir, updated)
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: cannot persist destroy verdict for %s: %s", session_id, exc)

    # 8) announcement (optional broadcaster, guarded).
    try:
        if broadcaster is not None and hasattr(broadcaster, "broadcast_simulate_destroyed"):
            broadcaster.broadcast_simulate_destroyed(
                session_id,
                {
                    "session_id": session_id,
                    "reason": reason,
                    "ok": fields["ok"],
                    "resources_destroyed": destroy_doc["resources_destroyed"],
                    "all_gone": bool(absence.get("all_gone")),
                },
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("sim lifecycle: simulate_destroyed broadcast failed (non-fatal): %s", exc)

    logger.info(
        "sim lifecycle: session %s destroy ok=%s resources=%s all_gone=%s artifacts=%d",
        session_id,
        fields["ok"],
        destroy_doc["resources_destroyed"],
        absence.get("all_gone"),
        len(artifacts),
    )
    return {
        "session_id": session_id,
        "already_destroyed": False,
        "ok": fields["ok"],
        "reason": reason,
        "resources_destroyed": destroy_doc["resources_destroyed"],
        "absence": absence,
        "destroyed_at": _iso(destroyed_at),
        "artifacts": artifacts,
    }


# ---------------------------------------------------------------------------
# Automatic garbage collection
# ---------------------------------------------------------------------------


def _candidate_sessions(workspace_root: str) -> List[str]:
    """Immediate child directories of the workspace root that are plausible sandboxes."""
    root = Path(workspace_root)
    if not root.is_dir():
        return []
    try:
        children = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError as exc:
        logger.warning("sim gc: cannot list %s: %s", root, exc)
        return []
    return [child.name for child in children]


async def gc_scan_once(
    *,
    workspace_root: Optional[str] = None,
    runner: Any = _AUTO,
    endpoint: Optional[str] = None,
    broadcaster: Any = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """One retention sweep: destroy every simulated stack whose deadline has passed.

    Scans the IMMEDIATE children of ``workspace_root`` for a readable ``sim_state.json``
    in status ``retained`` whose ``destroy_due_at`` lies in the past, then delegates to
    :func:`run_destroy_lifecycle` (which enforces the claim, so an in-flight or previously
    failed teardown is never hammered). Never raises — a broken session is reported in
    ``errors`` and the sweep continues.
    """
    root = str(workspace_root or os.environ.get("WORKSPACE_ROOT") or DEFAULT_WORKSPACE_ROOT)
    if runner is _AUTO:
        try:
            from services.tofu_runner import TofuRunner

            runner = TofuRunner()
        except Exception as exc:  # noqa: BLE001 - no runner => no sweeping today
            logger.warning("sim gc: runner unavailable (non-fatal): %s", exc)
            runner = None
    cutoff = now if isinstance(now, datetime) else now_utc()

    report: Dict[str, Any] = {"scanned": 0, "due": 0, "destroyed": [], "errors": []}
    for sid in _candidate_sessions(root):
        ws_dir = str(Path(root) / sid)
        state = read_state(ws_dir)
        if not state or state.get("status") != "retained":
            continue
        report["scanned"] += 1
        due_at = _parse_iso(state.get("destroy_due_at"))
        if due_at is None or cutoff < due_at:
            continue
        report["due"] += 1
        if runner is None:
            logger.warning("sim gc: no runner available; skipping %s", sid)
            continue
        try:
            descriptor = await run_destroy_lifecycle(
                sid, runner, ws_dir, endpoint=endpoint, broadcaster=broadcaster,
                reason="auto-retention-expired",
            )
            report["destroyed"].append(descriptor)
        except Exception as exc:  # noqa: BLE001 - one bad session must not stop the sweep
            logger.warning("sim gc: auto-destroy of %s failed: %s", sid, exc)
            report["errors"].append({"session_id": sid, "error": str(exc)})
    logger.info(
        "sim gc: scanned=%d due=%d destroyed=%d errors=%d root=%s",
        report["scanned"],
        report["due"],
        len(report["destroyed"]),
        len(report["errors"]),
        root,
    )
    return report


# ---------------------------------------------------------------------------
# Scheduler wiring (main.py lifespan)
# ---------------------------------------------------------------------------

#: Process-wide APScheduler handle (``None`` when the feature is disabled).
_scheduler: Any = None


def start_auto_destroy_scheduler(
    *, workspace_root: Optional[str] = None, broadcaster: Any = None
) -> bool:
    """Start the periodic retention sweeper; ``False`` whenever it cannot run.

    APScheduler is imported HERE and nowhere else: a deployment without the dependency
    simply keeps simulated stacks until somebody destroys them by hand, and the backend
    still boots.
    """
    global _scheduler
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
    except ImportError as exc:
        logger.warning("sim auto-destroy scheduler disabled (APScheduler missing): %s", exc)
        return False
    try:
        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            gc_scan_once,
            "interval",
            seconds=gc_interval_seconds(),
            kwargs={"workspace_root": workspace_root, "broadcaster": broadcaster},
            id=SCHEDULER_JOB_ID,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
            replace_existing=True,
        )
        scheduler.start()
        _scheduler = scheduler
        logger.info("sim auto-destroy scheduler started (interval=%ss)", gc_interval_seconds())
        return True
    except Exception as exc:  # noqa: BLE001 - scheduling is a convenience, never fatal
        logger.warning("sim auto-destroy scheduler failed to start: %s", exc)
        _scheduler = None
        return False


def stop_auto_destroy_scheduler() -> None:
    """Shut the sweeper down quietly; safe to call when it was never started."""
    global _scheduler
    scheduler = _scheduler
    _scheduler = None
    if scheduler is None:
        return
    try:
        if getattr(scheduler, "running", False):
            scheduler.shutdown(wait=False)
            logger.info("sim auto-destroy scheduler stopped")
    except Exception as exc:  # noqa: BLE001 - shutdown noise must never bubble
        logger.warning("sim auto-destroy scheduler stop failed (ignored): %s", exc)
