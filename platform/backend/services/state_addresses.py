# SPDX-License-Identifier: MPL-2.0
"""Inventory-from-state: tofu ADDRESSES <-> cloud identities <-> CM nodes (F2.6).

WHAT THIS MODULE OWNS
---------------------
OpenTofu state names things ``aws_instance.web[0]``. AWS names the same object
``i-0abc123``. Configuration management names it whatever its tags called it.
Nobody translated between those vocabularies until now:
:mod:`services.cm_inventory` reads only the ``outputs`` block, and
``drift_events.resource_address`` (migration 034) is a bare string. This module
fills the gap - one extractor plus the queries that consume it - and backs them
with the ``state_addresses`` table introduced by migration 035.

It splits along the same seam as :mod:`services.drift.events` and
:mod:`services.cm_inventory`: PURE parsing that any test can drive with a dict
const, and PERSISTENCE that must degrade rather than fail.

PUBLIC SURFACE
==============

=======================================================  =====================================
:func:`parse_state_resources`                            state dict -> address records (PURE).
:func:`extract_from_workspace`                           sandbox dir -> records + workspace id.
:coroutine:`refresh_workspace_mappings`                  extract every sandbox into the table.
:coroutine:`list_mappings`                               filtered inventory reads.
:coroutine:`set_manual_cm_node`                          human override (survives refreshes).
:coroutine:`correlate_drift_events`                      THE payoff: drift row + identity.
:coroutine:`summarize_mappings`                          coverage counters for the UI.
=======================================================  =====================================

FOUR RULES THIS MODULE REFUSES TO BREAK
---------------------------------------
1. MISSING STATE IS AN EMPTY RESULT, NOT AN ERROR. An unreadable, corrupt or
   absent ``terraform.tfstate`` yields ``[]`` with a warning - the posture
   :func:`services.cm_inventory.extract_outputs` already set. A pipeline that has
   not applied yet must not explode inside a correlation refresh.
2. NEVER INVENT AN IDENTITY. ``cloud_id``/``arn``/``cm_node`` carry what the
   state SAID and ``None`` everywhere else. A node name synthesised from the
   resource address would manufacture configuration-management targets nobody
   chose, and a converge aimed at a fabricated node is worse than no converge.
3. NO DATA SOURCES. ``mode != 'managed'`` entries are not infrastructure; they
   are reads performed WHILE planning. Indexing ``data.aws_ami.x`` would put
   thousands of provider snapshots into an inventory that drift correlates.
4. ABSENCE IS INFORMATION, SO NOTHING IS DELETED. Addresses missing from the
   newest extraction KEEP THEIR ROW with an ageing ``last_seen``. Deleting them
   would destroy the history that explains why an address stopped correlating -
   the same philosophy as the drift ledger (migration 034).

WHY A MANUAL OVERRIDE IS SACRED
-------------------------------
``cm_node_source`` distinguishes a name the extractor DERIVED from tags from one
a human asserted. The upsert only rewrites ``cm_node`` while the stored source
is ``'derived'``, so refreshing state can never silently undo an operator's
judgement. That guarantee lives in SQL (see :data:`_UPSERT_ADDRESS_SQL`), not in
Python, because the refresh is the thing that runs unsupervised.

OUT OF SCOPE
------------
Encrypted (F2.2) state blobs in MinIO are NOT decrypted here: extraction reads
the plaintext sandbox file, and a MinIO-backed extractor lands when the
decryption plumbing exposes one. Neither is a refresh hooked into the drift
scheduler or the apply pipeline yet - keeping the blast radius small is
deliberate; a follow-up can call :func:`refresh_workspace_mappings` post-apply.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from services.cm_inventory import (
    ADDRESS_KEYS,
    IDENTITY_KEYS,
    NAME_KEYS,
    TAG_NAME_KEYS,
    TFSTATE_FILENAME,
)
from services.drift.events import EVENT_STATUSES
from services.drift.scheduler import SAFE_NAME_RE, _as_utc, _looks_like_workspace
from services.session_meta import session_workspace_root
from services.state_backend import SESSION_META_FILENAME, SIM_MARKER_FILENAMES

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Only managed resources are infrastructure. A data source announces itself
#: explicitly (``mode: "data"``); an entry with NO mode at all is treated as
#: managed, because that spelling predates the field and hand-seeded fixtures
#: still use it. Refusing those would lose real infrastructure over cosmetics.
MODE_MANAGED = "managed"

#: Who decided a row's ``cm_node``. Mirrors the migration's CHECK constraint.
CM_NODE_SOURCE_DERIVED = "derived"
CM_NODE_SOURCE_MANUAL = "manual"

#: Provider attributes that identify the underlying cloud object, in the shared
#: precedence order :data:`services.cm_inventory.IDENTITY_KEYS` declares - minus
#: ``arn``, which is kept in its OWN column because it is a different kind of
#: fact (a globally unique locator, not an opaque provider handle).
_CLOUD_ID_KEYS: Tuple[str, ...] = tuple(key for key in IDENTITY_KEYS if key != "arn")

#: ARN locators. A tuple rather than a literal so the "first truthy wins" scan
#: stays the same shape everywhere in this module.
_ARN_KEYS: Tuple[str, ...] = ("arn",)

#: Pagination bounds - clamped, never rejected (dashboard ergonomics).
DEFAULT_LIMIT = 50
MIN_LIMIT = 1
MAX_LIMIT = 200

#: Unsafe characters collapsed inside a project attribution. Same spirit (and
#: practically the same pattern) as ``services.state_backend``'s namespace
#: scrubber: this value is DISPLAYED and joined on, never interpreted as a path.
_UNSAFE_ATTRIBUTION_CHARS = re.compile(r"[^A-Za-z0-9._/-]")

#: Why a sandbox contributed nothing. Stable tokens, not prose: a UI colours
#: them and an operator greps them.
SKIP_NO_STATE = "no_state_file"
SKIP_NOT_A_WORKSPACE = "not_a_workspace"
SKIP_SIMULATED = "simulated"
SKIP_UNSAFE_NAME = "unsafe_name"


# ---------------------------------------------------------------------------
# Statement shapes (column-explicit so positional driver rows stay readable)
# ---------------------------------------------------------------------------

#: Every column of ``state_addresses`` (migration 035), in DDL order. Selected
#: explicitly - never ``*`` - so widening the table cannot silently widen the
#: API contract, and a positional row can be mapped honestly.
_COLUMNS: Tuple[str, ...] = (
    "id",
    "workspace_id",
    "project_id",
    "resource_address",
    "resource_type",
    "cloud_id",
    "arn",
    "cm_node",
    "cm_node_source",
    "details",
    "first_seen",
    "last_seen",
    "created_at",
    "updated_at",
)

_SELECT_COLUMNS_SQL = "SELECT " + ", ".join(_COLUMNS) + " FROM state_addresses"

#: Existence probe for the manual-override branch: update-if-present, stub-insert
#: when the address has never been seen.
_FIND_ROW_SQL = (
    _SELECT_COLUMNS_SQL + " WHERE workspace_id = %(workspace_id)s "
    "AND resource_address = %(resource_address)s"
)

#: THE refresh statement. Conflict target is the unique index
#: ``uniq_state_addresses_ws_addr``; the two CASE expressions are what keep a
#: manual ``cm_node`` alive across unlimited refreshes. Timestamps come from the
#: DATABASE CLOCK on purpose - an extractor running late must not age rows it
#: merely refreshed (cf. ``drift_events.detected_at`` in migration 034).
_UPSERT_ADDRESS_SQL = (
    "INSERT INTO state_addresses "
    "(id, workspace_id, project_id, resource_address, resource_type, cloud_id, arn, "
    "cm_node, cm_node_source, details, first_seen, last_seen, created_at, updated_at) "
    "VALUES (%(id)s, %(workspace_id)s, %(project_id)s, %(resource_address)s, "
    "%(resource_type)s, %(cloud_id)s, %(arn)s, %(cm_node)s, %(cm_node_source)s, "
    "%(details)s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, "
    "CURRENT_TIMESTAMP) "
    "ON CONFLICT (workspace_id, resource_address) DO UPDATE SET "
    "project_id = COALESCE(EXCLUDED.project_id, state_addresses.project_id), "
    "resource_type = EXCLUDED.resource_type, "
    "cloud_id = EXCLUDED.cloud_id, "
    "arn = EXCLUDED.arn, "
    "cm_node = CASE WHEN state_addresses.cm_node_source = 'manual' "
    "THEN state_addresses.cm_node ELSE EXCLUDED.cm_node END, "
    "cm_node_source = CASE WHEN state_addresses.cm_node_source = 'manual' "
    "THEN 'manual' ELSE 'derived' END, "
    "details = EXCLUDED.details, "
    "last_seen = CURRENT_TIMESTAMP, "
    "updated_at = CURRENT_TIMESTAMP"
)

#: Manual stub for an address the extractor has never seen (the operator knows
#: about it before the next apply does). Cloud columns stay NULL - a stub claims
#: ONLY the human fact it was given. The ON CONFLICT arm makes a racing refresh
#: harmless instead of throwing a uniqueness violation into a request handler.
_INSERT_STUB_SQL = (
    "INSERT INTO state_addresses "
    "(id, workspace_id, project_id, resource_address, resource_type, cloud_id, arn, "
    "cm_node, cm_node_source, details, first_seen, last_seen, created_at, updated_at) "
    "VALUES (%(id)s, %(workspace_id)s, %(project_id)s, %(resource_address)s, "
    "%(resource_type)s, %(cloud_id)s, %(arn)s, %(cm_node)s, %(cm_node_source)s, "
    "%(details)s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, "
    "CURRENT_TIMESTAMP) "
    "ON CONFLICT (workspace_id, resource_address) DO UPDATE SET "
    "cm_node = EXCLUDED.cm_node, "
    "cm_node_source = 'manual', "
    "details = EXCLUDED.details, "
    "updated_at = CURRENT_TIMESTAMP"
)

#: Handing a node back to the extractor: the row goes back to ``'derived'`` with
#: a NULL name, so the next refresh may fill it from tags again.
_RESET_CM_NODE_SQL = (
    "UPDATE state_addresses SET cm_node = NULL, cm_node_source = 'derived', "
    "details = %(details)s, updated_at = CURRENT_TIMESTAMP "
    "WHERE workspace_id = %(workspace_id)s AND resource_address = %(resource_address)s"
)

_SET_CM_NODE_SQL = (
    "UPDATE state_addresses SET cm_node = %(cm_node)s, cm_node_source = 'manual', "
    "details = %(details)s, updated_at = CURRENT_TIMESTAMP "
    "WHERE workspace_id = %(workspace_id)s AND resource_address = %(resource_address)s"
)

#: The correlation read (F2.6's whole point): every drift event, LEFT-JOINED to
#: the identity the state disclosed for that address. Aggregate events
#: (``resource_address IS NULL``, migration 034) simply join to nothing and
#: surface with NULL identity - which is the truth, not a bug.
_CORRELATION_BASE_SQL = (
    "SELECT de.id, de.workspace_id, de.project_id, de.source, de.scan_id, "
    "de.resource_address, de.action, de.severity, de.status, de.detected_at, "
    "sa.id AS address_id, sa.cloud_id, sa.arn, sa.cm_node, sa.cm_node_source "
    "FROM drift_events de "
    "LEFT JOIN state_addresses sa "
    "ON sa.workspace_id = de.workspace_id "
    "AND sa.resource_address = de.resource_address"
)

#: Correlation projection, aliased names included (``address_id`` is the join
#: hit, not a column of either table).
_CORRELATION_COLUMNS: Tuple[str, ...] = (
    "id",
    "workspace_id",
    "project_id",
    "source",
    "scan_id",
    "resource_address",
    "action",
    "severity",
    "status",
    "detected_at",
    "address_id",
    "cloud_id",
    "arn",
    "cm_node",
    "cm_node_source",
)

_SUMMARY_COLUMNS: Tuple[str, ...] = (
    "total",
    "with_cloud_id",
    "with_arn",
    "with_cm_node",
    "manual_overrides",
    "oldest_last_seen",
)

#: Coverage counters. ``COUNT(col)`` ignores NULLs, which is exactly the
#: distinction that matters: "we know its ARN" versus "the state stayed quiet".
_SUMMARY_BASE_SQL = (
    "SELECT COUNT(*) AS total, COUNT(cloud_id) AS with_cloud_id, "
    "COUNT(arn) AS with_arn, COUNT(cm_node) AS with_cm_node, "
    "SUM(CASE WHEN cm_node_source = 'manual' THEN 1 ELSE 0 END) AS manual_overrides, "
    "MIN(last_seen) AS oldest_last_seen FROM state_addresses"
)

#: Equality filters, filter-name -> column. STATIC map on purpose: the only text
#: this module interpolates into SQL is a key it declares here, and every VALUE
#: travels as a named-parameter binding (routers/drift.py discipline).
_EQUALITY_FILTERS: Dict[str, str] = {
    "workspace_id": "workspace_id",
    "project_id": "project_id",
    "cloud_id": "cloud_id",
    "cm_node": "cm_node",
    "address": "resource_address",
}

#: Same whitelist for the drift-side read, qualified for the join.
_CORRELATION_FILTERS: Dict[str, str] = {
    "workspace_id": "de.workspace_id",
    "project_id": "de.project_id",
    "status": "de.status",
}


class UnknownStatus(ValueError):
    """A drift-status filter naming a state nobody defined.

    Raised by the SERVICE (domain vocabulary) and turned into a structured 422 by
    the router, so the service stays FastAPI-free while still refusing to answer
    "show me unresolved things" with an empty list that reads as "nothing is
    wrong".
    """


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, structurally identical to state_backend)
# ---------------------------------------------------------------------------


def _adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to "no db"
        logger.debug("db_provider unavailable - state addresses run without persistence")
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def _query(
    adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False
) -> Any:
    """Run one statement through whichever verb the adapter exposes."""
    reader = getattr(adapter, "execute_query", None)
    writer = getattr(adapter, "execute_command", None)
    runner = (writer if write else reader) or (reader if write else writer)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _rows_of(result: Any) -> List[Any]:
    """Driver results vary wildly; squeeze them into a list of rows."""
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    fetch_all = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


def _row_as_dict(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    """Map one driver row onto ``columns``, whatever shape the driver returned.

    Handles mappings, SQLAlchemy ``Row`` (``_mapping``), sqlite3 ``Row``
    (``keys()``) and positional sequences. A SHORT row yields ``None`` cells
    rather than an IndexError - a partially-populated cursor is a deployment
    problem to display, not a 500 to raise.
    """
    blank = {column: None for column in columns}
    if row is None:
        return blank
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
    return blank


def _clamp_limit(value: Any) -> int:
    """Clamp a requested page size into ``MIN_LIMIT..MAX_LIMIT`` (never 422)."""
    try:
        requested = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(MIN_LIMIT, min(requested, MAX_LIMIT))


def _coerce_offset(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _iso(value: Any) -> Optional[str]:
    """Timestamp -> ISO string (naive values assumed UTC, as everywhere else)."""
    coerced = _as_utc(value)
    return coerced.isoformat() if coerced is not None else None


def _decode_details(value: Any) -> Dict[str, Any]:
    """Parse the ``details`` JSON column into a dict, or ``{}``.

    Corrupt JSON degrades to an empty dict (logged) rather than poisoning a read:
    evidence being unusable is unfortunate, losing the row is not acceptable.
    """
    if value in (None, "", b"", bytearray()):
        return {}
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            logger.warning("state_addresses: details cell is not parsable JSON")
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


def _encode_details(details: Any) -> Optional[str]:
    """Serialize evidence for the TEXT column; ``None`` when there is none."""
    if not details:
        return None
    return json.dumps(details, sort_keys=True, default=str)


# ---------------------------------------------------------------------------
# Leg 1 - PURE parsing of the resources[] block
# ---------------------------------------------------------------------------


def _first_present(source: Mapping[str, Any], keys: Sequence[str]) -> Optional[str]:
    """First non-blank value among ``keys``, trimmed (else ``None``).

    BLANK-INCLUSIVE-BY-ACCIDENT is the trap this dodges: a provider that emitted
    ``"arn": ""`` or a whitespace pad would otherwise become an identity that
    looks real forever. Nested containers are skipped too - a tag MAP is not an
    identifier, however truthy it is.
    """
    for key in keys:
        raw = source.get(key)
        if raw is None or isinstance(raw, (Mapping, list, tuple, set)):
            continue
        text = str(raw).strip()
        if text:
            return text
    return None


def _module_prefix(module_field: Any) -> str:
    """Canonical ``module.<path>.`` prefix for a state entry's ``module`` field.

    Modern state spells EACH hop with its own qualifier (``"module.db"``, and
    ``"module.a.module.b"`` when nested); older and hand-seeded states omit it
    (``"db"``). Normalising both spellings onto one canonical form keeps a
    resource addressed identically regardless of which writer produced the file
    - and prevents the doubled ``module.module.db.`` nonsense a naive prefix
    would produce.
    """
    parts = [part for part in str(module_field or "").split(".") if part]
    hops: List[str] = []
    index = 0
    while index < len(parts):
        part = parts[index]
        if part == "module" and index + 1 < len(parts):
            hops.append(parts[index + 1])
            index += 2
            continue
        hops.append(part)
        index += 1
    return "".join(f"module.{hop}." for hop in hops)


def _index_suffix(index_key: Any) -> str:
    """Bracket notation for an instance's ``index_key`` (``''`` when singular).

    Spellings follow Terraform/OpenTofu themselves: ``[0]`` for ``count``,
    ``["prod"]`` for ``for_each`` string keys. Exotic keys (sets, objects) are
    rendered best-effort through their JSON form - rare enough that fidelity of
    the RENDERING matters less than never crashing the extractor over one.
    """
    if index_key is None:
        return ""
    if isinstance(index_key, bool):
        return f"[{'true' if index_key else 'false'}]"
    if isinstance(index_key, int):
        return f"[{index_key}]"
    if isinstance(index_key, float):
        return f"[{int(index_key)}]" if index_key.is_integer() else f'["{index_key}"]'
    if isinstance(index_key, str):
        escaped = index_key.replace("\\", "\\\\").replace('"', '\\"')
        return f'["{escaped}"]'
    return f'["{json.dumps(index_key, sort_keys=True, default=str)}"]'


def parse_state_resources(tfstate: Any) -> List[Dict[str, Any]]:
    """Walk a parsed ``terraform.tfstate`` and emit one record per INSTANCE.

    Args:
        tfstate: A parsed state document (usually straight out of
            :func:`json.loads`). Anything else - ``None``, a list, a string - is
            refused with ``[]`` and a warning.

    Returns:
        One dict per managed instance, carrying ``resource_address``,
        ``resource_type``, ``cloud_id``, ``arn``, ``cm_node``,
        ``cm_node_source`` (always ``'derived'`` here - only a human may write
        ``'manual'``) and a small ``details`` evidence mapping. Identity fields
        are ``None`` when the state disclosed nothing: this function NEVER
        invents an address, an id or a node name.
    """
    if not isinstance(tfstate, Mapping):
        logger.warning(
            "state addresses: unparsable state payload (%s)",
            type(tfstate).__name__,
        )
        return []

    resources = tfstate.get("resources")
    if not isinstance(resources, (list, tuple)):
        # No resources block: a pre-0.12 layout, an outputs-only fixture, or a
        # state that legitimately manages nothing. All equally uninteresting.
        logger.debug("state addresses: no resources[] block to parse")
        return []

    records: List[Dict[str, Any]] = []
    for entry in resources:
        if not isinstance(entry, Mapping):
            continue
        mode = str(entry.get("mode") or MODE_MANAGED).strip().lower()
        if mode != MODE_MANAGED:
            # Rule 3: data sources are READS, not infrastructure.
            continue
        resource_type = str(entry.get("type") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not resource_type or not name:
            # No type/name means no address can be spelled. Silently ignored and
            # counted nowhere: an entry this incomplete describes nothing.
            continue
        instances = entry.get("instances")
        if not isinstance(instances, (list, tuple)):
            continue

        prefix = _module_prefix(entry.get("module"))
        for instance in instances:
            if not isinstance(instance, Mapping):
                continue
            raw_attributes = instance.get("attributes")
            attributes = raw_attributes if isinstance(raw_attributes, Mapping) else {}
            suffix = _index_suffix(instance.get("index_key"))
            address = f"{prefix}{resource_type}.{name}{suffix}"
            records.append(
                {
                    "resource_address": address,
                    "resource_type": resource_type,
                    "cloud_id": _first_present(attributes, _CLOUD_ID_KEYS),
                    "arn": _first_present(attributes, _ARN_KEYS),
                    "cm_node": _derive_cm_node(attributes),
                    "cm_node_source": CM_NODE_SOURCE_DERIVED,
                    "details": _evidence(attributes, entry, instance),
                }
            )
    return records


def _derive_cm_node(attributes: Mapping[str, Any]) -> Optional[str]:
    """Node name the state itself suggests, else ``None`` (never synthesized).

    Tags win over loose attributes: a ``Name`` tag is a deliberate label chosen
    by whoever wrote the HCL, whereas ``hostname``/``label``/``alias`` may be
    incidental. Both orders come from the shared tuples in
    :mod:`services.cm_inventory`, so the CM inventory and this mapping agree on
    what a "name" is.
    """
    tags = attributes.get("tags")
    if isinstance(tags, Mapping):
        tagged = _first_present(tags, TAG_NAME_KEYS)
        if tagged:
            return tagged
    return _first_present(attributes, NAME_KEYS)


def _evidence(
    attributes: Mapping[str, Any],
    entry: Mapping[str, Any],
    instance: Mapping[str, Any],
) -> Dict[str, Any]:
    """Small, loggable proof of WHY a row says what it says.

    Reachable addresses (subset of :data:`services.cm_inventory.ADDRESS_KEYS`),
    the tag name behind ``cm_node``, the provider reference and the schema
    version. Empty slots are OMITTED rather than stored as ``null``: evidence
    that claims nothing is noise, and this column is TEXT, not a warehouse.
    """
    evidence: Dict[str, Any] = {
        key: attributes[key] for key in ADDRESS_KEYS if attributes.get(key)
    }
    tags = attributes.get("tags")
    if isinstance(tags, Mapping):
        tagged = _first_present(tags, TAG_NAME_KEYS)
        if tagged:
            evidence["tags_name"] = tagged
    provider = entry.get("provider")
    if provider:
        evidence["provider"] = str(provider)
    schema_version = instance.get("schema_version")
    if schema_version is not None:
        evidence["schema_version"] = schema_version
    return evidence


def extract_from_workspace(workspace: Any) -> List[Dict[str, Any]]:
    """Records for one sandbox directory (each stamped with its ``workspace_id``).

    Args:
        workspace: Sandbox directory holding ``terraform.tfstate`` (a ``str`` is
            accepted too).

    Returns:
        The parsed records, or ``[]`` when the file is missing, unreadable,
        corrupt or names no managed resource. Missing state is NORMAL - a
        pipeline that has not applied yet looks exactly like this.
    """
    raw = str(workspace or "").strip()
    if not raw:
        # Guarded BEFORE Path(): ``Path("")`` is ``"."``, which would happily go
        # looking for a state file in whatever the process happened to cwd into.
        return []
    folder = Path(raw)
    path = folder / TFSTATE_FILENAME
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.debug("state addresses: no %s in %s", TFSTATE_FILENAME, folder)
        return []
    except (OSError, ValueError) as exc:
        logger.warning("state addresses: unreadable %s: %s", path, exc)
        return []

    records = parse_state_resources(state)
    workspace_id = folder.name
    if not workspace_id:
        # "/" and friends: no identity to attach, and rule 4 of the house style
        # is no row without one.
        logger.warning("state addresses: cannot derive a workspace id from %s", folder)
        return []
    for record in records:
        record["workspace_id"] = workspace_id
    return records


# ---------------------------------------------------------------------------
# Leg 2 - sandbox discovery + the refresh upsert
# ---------------------------------------------------------------------------


def _read_session_meta(workspace: Path) -> Dict[str, Any]:
    """Parsed ``.iacgenie-tofu.json`` (``{}`` when absent/unparsable - never raises).

    Twin of ``services.state_backend._read_session_meta``; duplicated rather than
    imported so this module keeps working if the state-backend lane changes
    underneath it (same reasoning as that module's own constant duplication).
    """
    path = workspace / SESSION_META_FILENAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _is_sim_workspace(workspace: Path) -> bool:
    """True for VFY-3.x simulated sandboxes (throwaway infra, excluded).

    Mirrors ``services.state_backend._is_sim_workspace``: the sim flow's own
    artefacts, plus an explicit ``"sim": true`` in the session meta for callers
    that know better than any heuristic. Simulated stacks describe machines that
    never existed, so correlating them would invent phantom identities.
    """
    if any((workspace / name).exists() for name in SIM_MARKER_FILENAMES):
        return True
    return _read_session_meta(workspace).get("sim") is True


def _attribution_project_id(workspace: Path) -> Optional[str]:
    """Nullable project attribution from the session meta, safely collapsed.

    Unlike ``services.state_backend._resolve_project_id`` there is no fallback
    here: an UNKNOWN project stays NULL rather than being disguised as the
    session id. ``project_id`` in this table is attribution, not a namespace.
    """
    raw = _read_session_meta(workspace).get("project_id")
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = _UNSAFE_ATTRIBUTION_CHARS.sub("-", raw.strip()).strip("-.")
    return cleaned or None


def _candidate_directories(root: Path, session_id: str) -> List[Path]:
    """Directories to consider: one named sandbox, or every immediate child.

    Immediate children ONLY - deeper trees belong to nested tools, not to
    session sandboxes (same restriction ``services.drift.scheduler`` applies).
    """
    if session_id:
        return [root / session_id]
    if not root.is_dir():
        logger.debug("state addresses: workspace root %s is not a directory", root)
        return []
    try:
        return sorted(path for path in root.iterdir() if path.is_dir())
    except OSError as exc:
        logger.warning("state addresses: cannot list %s: %s", root, exc)
        return []


def _upsert_params(
    record: Mapping[str, Any], *, workspace_id: str, project_id: Optional[str]
) -> Dict[str, Any]:
    """Bind one extracted record to :data:`_UPSERT_ADDRESS_SQL`.

    ``cm_node_source`` is always ``'derived'`` on the way IN; the SQL decides
    whether the stored row keeps its manual value. Fresh ids are minted per
    refresh because the conflict target - not the primary key - is what dedupes.
    """
    return {
        "id": uuid.uuid4().hex,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "resource_address": str(record.get("resource_address") or ""),
        "resource_type": record.get("resource_type"),
        "cloud_id": record.get("cloud_id"),
        "arn": record.get("arn"),
        "cm_node": record.get("cm_node"),
        "cm_node_source": CM_NODE_SOURCE_DERIVED,
        "details": _encode_details(record.get("details")),
    }


async def refresh_workspace_mappings(*, session_id: Optional[str] = None) -> Dict[str, Any]:
    """Extract every eligible sandbox's state into ``state_addresses``.

    Args:
        session_id: Restrict to ONE sandbox. Validated against the same grammar
            the drift lane uses (``SAFE_NAME_RE``), so a crafted id can never
            become a path fragment. Omit to sweep the whole workspace root.

    Returns:
        ``{"workspaces": n, "addresses_upserted": m, "skipped": [...],
        "errors": [...]}`` - or ``{"ok": False, "error": "DATABASE_UNAVAILABLE"}``
        when no adapter is connected. NEVER fakes success: a refresh that could
        not reach the database reports that, because a silent zero-count looks
        exactly like "nothing changed" on every dashboard we have.

    Skips (reported, never fatal): unknown sandbox names, directories without
    ``terraform.tfstate``, directories that are not OpenTofu workspaces, and
    simulated sandboxes. Per-row database faults are collected in ``errors`` so
    one poisoned record cannot abort the remaining sandboxes.
    """
    adapter = _adapter()
    if adapter is None:
        logger.warning("state addresses: no database adapter - nothing was refreshed")
        return {"ok": False, "error": "DATABASE_UNAVAILABLE"}

    wanted = str(session_id or "").strip()
    skipped: List[Dict[str, str]] = []
    errors: List[Dict[str, str]] = []

    if wanted and not SAFE_NAME_RE.fullmatch(wanted):
        # Traversal defence, stated up front: refuse rather than discover it
        # halfway through a filesystem walk.
        logger.warning("state addresses: refused unsafe session_id %r", wanted)
        return {
            "workspaces": 0,
            "addresses_upserted": 0,
            "skipped": [],
            "errors": [{"workspace_id": wanted, "error": SKIP_UNSAFE_NAME}],
        }

    root = Path(session_workspace_root())
    workspaces = 0
    upserted = 0

    for directory in _candidate_directories(root, wanted):
        workspace_id = directory.name
        if not SAFE_NAME_RE.fullmatch(workspace_id):
            skipped.append({"workspace_id": workspace_id, "reason": SKIP_UNSAFE_NAME})
            continue
        if not (directory / TFSTATE_FILENAME).is_file():
            skipped.append({"workspace_id": workspace_id, "reason": SKIP_NO_STATE})
            continue
        if not _looks_like_workspace(directory):
            skipped.append({"workspace_id": workspace_id, "reason": SKIP_NOT_A_WORKSPACE})
            continue
        if _is_sim_workspace(directory):
            skipped.append({"workspace_id": workspace_id, "reason": SKIP_SIMULATED})
            continue

        project_id = _attribution_project_id(directory)
        try:
            records = extract_from_workspace(directory)
        except Exception as exc:  # noqa: BLE001 - one bad sandbox, not a dead sweep
            logger.warning("state addresses: cannot read %s: %s", directory, exc)
            errors.append({"workspace_id": workspace_id, "error": str(exc)})
            continue

        workspaces += 1
        for record in records:
            params = _upsert_params(record, workspace_id=workspace_id, project_id=project_id)
            try:
                await _query(adapter, _UPSERT_ADDRESS_SQL, params, write=True)
            except Exception as exc:  # noqa: BLE001 - keep going, report honestly
                logger.warning(
                    "state addresses: upsert failed for %s: %s",
                    params.get("resource_address"),
                    exc,
                )
                errors.append(
                    {
                        "workspace_id": workspace_id,
                        "error": f"upsert failed for {params.get('resource_address')}",
                    }
                )
                continue
            upserted += 1

        logger.info(
            "state addresses: refreshed %s address(es) for %s (project=%s)",
            len(records),
            workspace_id,
            project_id or "-",
        )

    logger.info(
        "state addresses: refreshed %s workspace(s), %s address(es), %s skipped, %s errored",
        workspaces,
        upserted,
        len(skipped),
        len(errors),
    )
    return {
        "workspaces": workspaces,
        "addresses_upserted": upserted,
        "skipped": skipped,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Leg 3 - reads (inventory, correlation, coverage)
# ---------------------------------------------------------------------------


def _build_where(
    filters: Mapping[str, Any], columns: Mapping[str, str]
) -> Tuple[str, Dict[str, Any]]:
    """Validated filters -> ``(WHERE-clause, bound-params)``.

    Clause FRAGMENTS come from the whitelists or from literals this module owns;
    every USER VALUE is bound by name. Nothing the caller typed is concatenated
    into SQL, which is what makes dynamic assembly safe.
    """
    clauses: List[str] = []
    params: Dict[str, Any] = {}
    for name, column in columns.items():
        value = str(filters.get(name) or "").strip()
        if not value:
            continue
        clauses.append(f"{column} = %{name}s")
        params[name] = value
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


async def _find_row(
    adapter: Any, workspace_id: str, resource_address: str
) -> Dict[str, Any]:
    """One mapping row as a dict, or ``{}`` when the address is unknown."""
    params = {"workspace_id": workspace_id, "resource_address": resource_address}
    rows = _rows_of(await _query(adapter, _FIND_ROW_SQL, params))
    return _row_as_dict(rows[0], _COLUMNS) if rows else {}


def _mapping_view(record: Mapping[str, Any]) -> Dict[str, Any]:
    """One ``state_addresses`` row as the API returns it."""
    return {
        "id": str(record.get("id") or ""),
        "workspace_id": str(record.get("workspace_id") or ""),
        "project_id": record.get("project_id"),
        "resource_address": record.get("resource_address"),
        "resource_type": record.get("resource_type"),
        "cloud_id": record.get("cloud_id"),
        "arn": record.get("arn"),
        "cm_node": record.get("cm_node"),
        "cm_node_source": str(record.get("cm_node_source") or CM_NODE_SOURCE_DERIVED),
        "details": _decode_details(record.get("details")),
        "first_seen": _iso(record.get("first_seen")),
        "last_seen": _iso(record.get("last_seen")),
        "created_at": _iso(record.get("created_at")),
        "updated_at": _iso(record.get("updated_at")),
    }


async def list_mappings(
    adapter: Any,
    *,
    workspace_id: Optional[str] = None,
    project_id: Optional[str] = None,
    cloud_id: Optional[str] = None,
    cm_node: Optional[str] = None,
    address: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """Filtered inventory rows, alphabetically by ``(workspace_id, address)``.

    Alphabetical rather than chronological: an inventory is LOOKED UP by name,
    and a stable order is what makes paging through it comprehensible. Filters
    are equality-only and always bound as parameters.
    """
    where, params = _build_where(
        {
            "workspace_id": workspace_id,
            "project_id": project_id,
            "cloud_id": cloud_id,
            "cm_node": cm_node,
            "address": address,
        },
        _EQUALITY_FILTERS,
    )
    params["limit"] = _clamp_limit(limit)
    params["offset"] = _coerce_offset(offset)

    sql = (
        f"{_SELECT_COLUMNS_SQL}{where} "
        "ORDER BY workspace_id, resource_address "
        "LIMIT %(limit)s OFFSET %(offset)s"
    )
    rows = _rows_of(await _query(adapter, sql, params))
    return [_mapping_view(_row_as_dict(row, _COLUMNS)) for row in rows]


def _correlation_view(record: Mapping[str, Any]) -> Dict[str, Any]:
    """One correlated drift row: the event PLUS whatever identity matched.

    ``correlated`` is the boolean a UI actually needs; ``address_id`` staying
    ``None`` means the state never described that address (renamed resource,
    aggregate event, or a sandbox whose state was never extracted).
    """
    view = {
        "id": str(record.get("id") or ""),
        "workspace_id": str(record.get("workspace_id") or ""),
        "project_id": record.get("project_id"),
        "source": record.get("source"),
        "scan_id": record.get("scan_id"),
        "resource_address": record.get("resource_address"),
        "action": record.get("action"),
        "severity": record.get("severity"),
        "status": record.get("status"),
        "detected_at": _iso(record.get("detected_at")),
        "address_id": record.get("address_id"),
        "cloud_id": record.get("cloud_id"),
        "arn": record.get("arn"),
        "cm_node": record.get("cm_node"),
        "cm_node_source": record.get("cm_node_source"),
    }
    view["correlated"] = view["address_id"] is not None
    return view


async def correlate_drift_events(
    adapter: Any,
    *,
    workspace_id: Optional[str] = None,
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """Drift events LEFT-JOINED to their cloud/CM identity (F2.6's payoff).

    Args:
        adapter: Live DB adapter.
        workspace_id: Restrict to one sandbox.
        project_id: Restrict to one project.
        status: Event state; must be a member of
            :data:`services.drift.events.EVENT_STATUSES` or
            :exc:`UnknownStatus` is raised (an unknown state answered with ``[]``
            would read as "nothing is wrong").
        limit: Page size, clamped to ``MIN_LIMIT..MAX_LIMIT``.
        offset: Rows to skip.

    Returns:
        Newest detections first, each row flagged ``correlated``. Aggregate
        events (NULL address) appear with NULL identity - the honest outcome.
    """
    if status is not None and str(status).strip():
        token = str(status).strip()
        if token not in tuple(EVENT_STATUSES):
            raise UnknownStatus(
                f"Unknown '{token}'. Known values: {', '.join(EVENT_STATUSES)}."
            )

    where, params = _build_where(
        {"workspace_id": workspace_id, "project_id": project_id, "status": status},
        _CORRELATION_FILTERS,
    )
    params["limit"] = _clamp_limit(limit)
    params["offset"] = _coerce_offset(offset)

    sql = (
        f"{_CORRELATION_BASE_SQL}{where} "
        "ORDER BY de.detected_at DESC, de.id "
        "LIMIT %(limit)s OFFSET %(offset)s"
    )
    rows = _rows_of(await _query(adapter, sql, params))
    return [_correlation_view(_row_as_dict(row, _CORRELATION_COLUMNS)) for row in rows]


async def summarize_mappings(
    adapter: Any, *, workspace_id: Optional[str] = None
) -> Dict[str, Any]:
    """Coverage counters for one sandbox (or the whole table).

    Answers "how much of this inventory can we actually ACT on?" - rows with a
    cloud id can be reached, rows with a CM node can be converged, and
    ``oldest_last_seen`` is the staleness signal that separates "unchanged" from
    "nobody has refreshed this in weeks".
    """
    where, params = _build_where(
        {"workspace_id": workspace_id}, {"workspace_id": "workspace_id"}
    )
    sql = f"{_SUMMARY_BASE_SQL}{where}"
    rows = _rows_of(await _query(adapter, sql, params))
    record = _row_as_dict(rows[0] if rows else None, _SUMMARY_COLUMNS)
    return {
        "total": int(record.get("total") or 0),
        "with_cloud_id": int(record.get("with_cloud_id") or 0),
        "with_arn": int(record.get("with_arn") or 0),
        "with_cm_node": int(record.get("with_cm_node") or 0),
        "manual_overrides": int(record.get("manual_overrides") or 0),
        "oldest_last_seen": _iso(record.get("oldest_last_seen")),
    }


async def set_manual_cm_node(
    adapter: Any,
    *,
    workspace_id: str,
    resource_address: str,
    cm_node: Optional[str],
    actor: str,
) -> Dict[str, Any]:
    """Pin (or release) the CM node name for one address.

    Pinning stamps ``cm_node_source = 'manual'``, which is the flag the refresh
    upsert respects - so the override survives every future extraction. Passing
    ``cm_node=None`` RELEASES it: the row returns to ``'derived'`` with a NULL
    name and the next refresh may fill it from tags again.

    An address the extractor has never seen gets a STUB row rather than a 404:
    operators routinely know a node name before the next apply records the
    resource, and dropping that knowledge would waste the one thing only a human
    can contribute. Cloud columns stay NULL on a stub - a stub claims only what
    it was told.

    The actor is folded into ``details.manual_set_by`` alongside the other
    evidence (merged, never clobbered), so the audit trail lives with the row it
    explains. The STORED row is re-read before answering: responding with the
    REQUESTED state would let this function describe an override that a racing
    refresh never committed.
    """
    workspace = str(workspace_id or "").strip()
    address = str(resource_address or "").strip()
    name = str(cm_node).strip() if cm_node is not None else None
    who = str(actor or "").strip()

    existing = await _find_row(adapter, workspace, address)
    details = _decode_details(existing.get("details")) if existing else {}
    if name:
        details["manual_set_by"] = who or "anonymous"
    else:
        # Released: the previous actor's stamp describes an act that was undone.
        details.pop("manual_set_by", None)

    params: Dict[str, Any] = {
        "workspace_id": workspace,
        "resource_address": address,
        "cm_node": name or None,
        "details": _encode_details(details),
    }

    if not existing:
        params.update(
            {
                "id": uuid.uuid4().hex,
                "project_id": None,
                "resource_type": None,
                "cloud_id": None,
                "arn": None,
                "cm_node_source": CM_NODE_SOURCE_MANUAL,
            }
        )
        await _query(adapter, _INSERT_STUB_SQL, params, write=True)
    elif name:
        await _query(adapter, _SET_CM_NODE_SQL, params, write=True)
    else:
        await _query(adapter, _RESET_CM_NODE_SQL, params, write=True)

    stored = await _find_row(adapter, workspace, address)
    view = _mapping_view(stored)
    logger.info(
        "state addresses: %s cm_node %r for %s/%s by %s",
        "released" if not name else "set",
        name,
        workspace,
        address,
        who or "anonymous",
    )
    return view
