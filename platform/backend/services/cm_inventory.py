# SPDX-License-Identifier: MPL-2.0
"""Inventory building: tofu OUTPUTS -> configuration-management host list (F1.3).

WHY THIS MODULE EXISTS
----------------------
The CONFIGURE stage of the pipeline has one question to answer before it can
converge anything: WHICH machines belong to this stack? The honest answer is
already sitting in the workspace - ``terraform.tfstate`` records the ``outputs``
block of whatever ``tofu apply`` produced, and those outputs are precisely the
addresses the stack published for itself (``web_public_ips``,
``instance_ids``, a map of name->dns, ...).

So this module performs the translation, offline and without a cloud API call:

1. :func:`extract_outputs` reads ``<work_dir>/terraform.tfstate`` and returns its
   ``outputs`` block (or ``{}`` - see the honesty rule below).
2. :func:`build_inventory` recognises the shapes Terraform/OpenTofu actually emit
   and produces ``{"hosts": [...]}`` shaped for
   :func:`services.cm_runner.normalize_hosts`, which turns it into an
   ``inventory.ini`` (ansible), Bolt nodes (puppet) or attributes (chef).

WHY NOT ``tofu output``
-----------------------
Shelling out would mean another subprocess on the hot path, and
:data:`services.tofu_runner.VALID_COMMANDS` is a CLOSED allowlist that does not
contain ``output``; even where it allowed it, stdout is captured under a 4 KB cap
and a large fleet's outputs would arrive silently TRUNCATED. Reading the state
file the apply already wrote is cheaper, total and reproducible.

THREE RULES THIS MODULE REFUSES TO BREAK
----------------------------------------
1. MISSING STATE IS AN EMPTY INVENTORY, NOT AN ERROR. An unreadable or corrupt
   ``terraform.tfstate`` yields ``{}`` with a warning - the same posture
   :func:`services.sim_lifecycle.expected_from_state` takes. A pipeline that has
   not applied yet must not explode inside a configuration-management stage.
2. NEVER INVENT AN ADDRESS OR A USER. A host record carries what the state said
   and ``None`` everywhere else; :func:`~services.cm_runner.normalize_hosts`
   downstream honours that (ansible simply omits the hostvar). Guessing
   ``ubuntu`` or port 22 would turn a connectivity problem into a mystery.
3. NO HOST WITHOUT A NAME. Entries lacking any usable identity are dropped and
   counted in ``discarded`` instead of becoming anonymous lines in an inventory
   file that a converge would then act upon.

An EMPTY host list is legal (a stack may legitimately export no addresses) but
always warned about: silently converging zero machines looks identical to a
successful converge in every dashboard we have.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

#: State file written next to the HCL by ``tofu apply`` (shared with
#: services.sim_lifecycle.TFSTATE_FILENAME).
TFSTATE_FILENAME = "terraform.tfstate"

#: Keys that plausibly hold a routable address, MOST SPECIFIC FIRST. Order is
#: precedence: a public IP beats a DNS name beats a private address.
ADDRESS_KEYS: Tuple[str, ...] = (
    "public_ip",
    "public_dns",
    "ip_address",
    "ipv4",
    "private_ip",
    "private_dns",
    "address",
    "host",
    "endpoint",
)

#: Keys that plausibly hold a display name for the host.
NAME_KEYS: Tuple[str, ...] = ("hostname", "name", "node_name", "label", "alias")

#: Keys that identify the underlying cloud object (last-resort hostname).
IDENTITY_KEYS: Tuple[str, ...] = ("instance_id", "id", "asset_id", "resource_id", "arn")

#: Explicit transport hints honoured when the state happens to carry them.
PORT_KEYS: Tuple[str, ...] = ("port", "ssh_port", "management_port")
USER_KEYS: Tuple[str, ...] = ("user", "username", "ssh_user", "ami_user")

#: Tag namespaces inspected for a friendly name (AWS/Azure/GCP spellings).
TAG_NAME_KEYS: Tuple[str, ...] = ("Name", "name")

#: Group membership hinted by tags, when a template bothers to set them.
TAG_GROUP_KEYS: Tuple[str, ...] = ("Role", "role", "Component", "component", "Tier", "tier")

#: Characters tolerated inside an ansible/Bolt group name.
_UNSAFE_GROUP_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")

# ---------------------------------------------------------------------------
# Leg 1 - read the outputs the apply left behind
# ---------------------------------------------------------------------------


def extract_outputs(work_dir: Any) -> Dict[str, Any]:
    """Return the ``outputs`` block of ``<work_dir>/terraform.tfstate``.

    Args:
        work_dir: Workspace directory of an applied stack (may be ``None``).

    Returns:
        The raw outputs mapping, keyed by output name. ``{}`` when there is no
        workspace, no state file, unparsable JSON or an unexpected top-level
        shape - an honest "nothing to inventory", never a raised error.
    """
    folder = str(work_dir or "").strip()
    if not folder:
        return {}
    path = Path(folder) / TFSTATE_FILENAME
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.debug("cm inventory: no %s in %s", TFSTATE_FILENAME, folder)
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("cm inventory: unreadable %s: %s", path, exc)
        return {}
    if not isinstance(state, Mapping):
        logger.warning("cm inventory: %s is not a state object", path)
        return {}
    outputs = state.get("outputs")
    if not isinstance(outputs, Mapping):
        # Applied cleanly but exported nothing (or a pre-0.12 state layout).
        return {}
    return {str(key): value for key, value in outputs.items()}


# ---------------------------------------------------------------------------
# Leg 2 - recognise the shapes and emit an inventory
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Leg 2 - recognise the shapes and emit an inventory
# ---------------------------------------------------------------------------

#: Address-likeness test applied to SYNTHESISED hosts only (flat maps/lists).
#: ``region = "eu-west-1"`` must not become a machine; ``52.1.2.3`` and
#: ``web1.internal`` must. Structurally recognised nodes bypass this test -
#: their presence next to an address key is proof enough.
_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_HOSTNAME = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


def _first_key(node: Mapping[str, Any], keys: Iterable[str]) -> Optional[str]:
    """First non-blank value among ``keys`` (nested dotted keys included)."""
    for key in keys:
        if "." in key:
            head, _, tail = key.partition(".")
            nested = node.get(head)
            if isinstance(nested, Mapping):
                inner = nested.get(tail)
                if inner not in (None, ""):
                    return str(inner)
            continue
        raw = node.get(key)
        if raw not in (None, ""):
            return str(raw)
    return None


def _unwrap_value(output_body: Any) -> Any:
    """Peel the ``{"value": ..., "type": ...}`` wrapper Terraform puts on outputs."""
    if isinstance(output_body, Mapping) and "value" in output_body:
        return output_body.get("value")
    return output_body


def _looks_like_address(text: Any) -> bool:
    """Is this string plausibly a routable address (rather than a label)?"""
    candidate = str(text or "").strip()
    if not candidate or any(char.isspace() for char in candidate):
        return False
    return bool(_IPV4.match(candidate) or _HOSTNAME.match(candidate))


def _looks_like_node(node: Mapping[str, Any]) -> bool:
    """Does this mapping describe one machine rather than incidental metadata?"""
    if _first_key(node, ADDRESS_KEYS) is not None:
        return True
    tags = node.get("tags")
    if isinstance(tags, Mapping) and _first_key(tags, TAG_NAME_KEYS) is not None:
        return True
    return _first_key(node, (*NAME_KEYS, *IDENTITY_KEYS)) is not None


def _collect_nodes(value: Any, sink: List[Mapping[str, Any]]) -> None:
    """Depth-first harvest of every mapping that looks like a host."""
    if isinstance(value, Mapping):
        if _looks_like_node(value):
            sink.append(value)
        for nested in value.values():
            if isinstance(nested, (Mapping, list, tuple)):
                _collect_nodes(nested, sink)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (Mapping, list, tuple)):
                _collect_nodes(item, sink)


def _hostname_of(node: Mapping[str, Any]) -> Optional[str]:
    """Best available display name, falling back to the cloud object id."""
    tags = node.get("tags")
    if isinstance(tags, Mapping):
        tagged = _first_key(tags, TAG_NAME_KEYS)
        if tagged:
            return tagged
    return _first_key(node, (*NAME_KEYS, *IDENTITY_KEYS))


def _groups_of(node: Mapping[str, Any], fallback: str) -> List[str]:
    """Tag-declared groups, else the output stem the host was harvested from."""
    tags = node.get("tags")
    declared: List[str] = []
    if isinstance(tags, Mapping):
        for key in TAG_GROUP_KEYS:
            raw = tags.get(key)
            if raw not in (None, ""):
                declared.append(_sanitize_group(str(raw)))
    if declared:
        return list(dict.fromkeys(declared))
    return [fallback] if fallback else []


def _sanitize_group(stem: str) -> str:
    cleaned = _UNSAFE_GROUP_CHARS.sub("-", str(stem)).strip("-.")
    return cleaned or "ungrouped"


def _record(
    hostname: str,
    address: Optional[str],
    groups: List[str],
    *,
    port: Optional[int] = None,
    user: Optional[str] = None,
    synthetic: bool = False,
) -> Dict[str, Any]:
    """One normalised host record (shape consumed by ``cm_runner.normalize_hosts``)."""
    record: Dict[str, Any] = {
        "hostname": hostname,
        "address": address,
        "port": port,
        "user": user,
        "groups": list(dict.fromkeys(groups)),
    }
    if synthetic:
        # Flagged so a reviewer can tell "the stack called it web1" apart from
        # "we numbered it lb_addresses-0 because the output was a bare list".
        record["synthetic_hostname"] = True
    return record


def _records_from_nodes(nodes: Iterable[Mapping[str, Any]], group: str) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for node in nodes:
        hostname = _hostname_of(node)
        if not hostname:
            continue
        port_raw = _first_key(node, PORT_KEYS)
        try:
            port = int(port_raw) if port_raw else None
        except (TypeError, ValueError):
            port = None
        records.append(
            _record(
                hostname,
                _first_key(node, ADDRESS_KEYS),
                _groups_of(node, group),
                port=port,
                user=_first_key(node, USER_KEYS),
            )
        )
    return records


def _records_from_flat(stem: str, value: Any) -> List[Dict[str, Any]]:
    """Flat-map / flat-list exports become hosts too.

    ``endpoints = {web1 = "10.0.0.5"}`` and ``web_ips = ["10.0.0.5", "10.0.0.6"]``
    are ordinary ways to publish a fleet, and refusing them would mean "no
    inventory" for perfectly described stacks. Values are screened through
    :func:`_looks_like_address` so a stray scalar export cannot masquerade as a
    machine, and ordinals are marked ``synthetic_hostname``.
    """
    group = _sanitize_group(stem)
    records: List[Dict[str, Any]] = []

    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(item, Mapping) or not _looks_like_address(item):
                continue
            records.append(_record(str(key), str(item).strip(), [group]))
        return records

    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            if isinstance(item, Mapping) or not _looks_like_address(item):
                continue
            records.append(
                _record(f"{group}-{index}", str(item).strip(), [group], synthetic=True)
            )
        return records

    # A lone scalar (a region, an AMI id, a count) describes the STACK, not a
    # host. Ignoring it is the difference between an accurate inventory and a
    # pipeline that tries to SSH into "eu-west-1".
    return []


def _merge_record(index: Dict[str, Dict[str, Any]], record: Dict[str, Any]) -> None:
    """Add ``record``, folding it into an existing host instead of duplicating."""
    existing = index.get(record["hostname"])
    if existing is None:
        index[record["hostname"]] = record
        return
    for field in ("address", "port", "user"):
        if existing.get(field) in (None, "") and record.get(field) not in (None, ""):
            existing[field] = record[field]
    merged = list(existing.get("groups") or [])
    for name in record.get("groups") or []:
        if name not in merged:
            merged.append(name)
    existing["groups"] = merged


def build_inventory(outputs: Any) -> Dict[str, Any]:
    """Translate tofu outputs into a ``{"hosts": [...]}`` inventory.

    Args:
        outputs: Whatever :func:`extract_outputs` returned (tolerates ``None``).

    Returns:
        ``{"hosts": [...], "groups": {...}, "meta": {...}}``. ``hosts`` entries
        carry ``hostname``/``address``/``port``/``user``/``groups`` and feed
        :func:`services.cm_runner.normalize_hosts` unchanged. Unknown transport
        facts stay ``None`` - this function never invents an address or a user.
        An empty ``hosts`` list is LEGAL and always warned about.
    """
    if not isinstance(outputs, Mapping):
        outputs = {}

    index: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    discarded = 0
    sources: List[str] = []
    # Card P4.1: per-output-stem host identities, keyed by the RAW output name.
    # Feeds :func:`build_target_refs` (selector -> resource -> hosts); additive
    # meta only, every existing consumer reads ``hosts``/``groups`` per-key.
    output_hosts: Dict[str, List[str]] = {}

    for stem, body in outputs.items():
        value = _unwrap_value(body)
        if value is None:
            continue
        group = _sanitize_group(str(stem))

        nodes: List[Mapping[str, Any]] = []
        _collect_nodes(value, nodes)
        if nodes:
            records = _records_from_nodes(nodes, group)
            sources.append(str(stem))
        else:
            records = _records_from_flat(str(stem), value)
            if records:
                sources.append(str(stem))

        identities: List[str] = []
        for record in records:
            identity = str(record.get("address") or record.get("hostname") or "")
            if identity and identity not in identities:
                identities.append(identity)
        if identities:
            output_hosts[str(stem)] = identities

        for record in records:
            if record["hostname"] not in index:
                order.append(record["hostname"])
            _merge_record(index, record)
        if not records:
            # Counted, not guessed at: an output that yielded nothing tells us
            # the stack exported something we do not understand, which is worth
            # surfacing in the run summary rather than hiding.
            discarded += 1

    hosts = [index[name] for name in order]
    grouped: Dict[str, List[str]] = {}
    for host in hosts:
        for name in host.get("groups") or []:
            grouped.setdefault(name, []).append(str(host.get("hostname")))

    meta = {
        "outputs_examined": len(list(outputs.keys())),
        "sources": sources,
        "ignored_outputs": discarded,
        "generator": "services.cm_inventory",
        # Card P4.1: {output stem: [host identities]} for target_refs derivation.
        "output_hosts": output_hosts,
    }
    inventory = {"hosts": hosts, "groups": grouped, "meta": meta}

    if not hosts:
        logger.warning(
            "cm inventory: no hosts derived from %s output(s) %s - the CONFIGURE "
            "stage would converge ZERO machines",
            meta["outputs_examined"],
            sorted(map(str, outputs.keys())) or "[]",
        )
    else:
        logger.info(
            "cm inventory: %s host(s) from output(s) %s",
            len(hosts),
            ", ".join(sources) or "-",
        )
    return inventory


#: Trailing bracket suffixes on a selector address (``aws_instance.web[0]``),
#: stripped repeatedly until stable - the same rule P3.1's resolver applies.
_SELECTOR_BRACKET_RE = re.compile(r"\[[^\]]*\]\s*$")


def _base_selector_address(selector: Any) -> str:
    """The selector's BASE resource address (trailing bracket suffixes stripped)."""
    s = str(selector or "").strip()
    previous: Optional[str] = None
    while s != previous:
        previous = s
        s = _SELECTOR_BRACKET_RE.sub("", s).strip()
    return s


def build_target_refs(
    inventory: Any, spec: Any, work_dir: Any = None
) -> Dict[str, List[str]]:
    """Map each CM component's declared selector to its concrete host identities.

    Card P4.1 (drift-event correlation). The canonical shape is the JSON object
    ``{base_resource_address: [host identities]}`` - e.g.
    ``{"aws_instance.web": ["52.10.0.10", "web-2.example.com"]}`` - which P4.2
    joins against Layer A ``resource_address`` values to annotate "config drift
    caused by infra drift".

    * Selectors come from the CM components' ``targets.selector`` in ``spec``
      (tolerant of ``None``/junk/JSON strings via
      :func:`services.spec_components._parse_spec`; junk -> ``{}``).
    * Resolution reuses P3.1's :func:`services.output_contract.resolve_selector`
      against the workspace's ``output`` block bodies when ``work_dir`` is given
      (R1 expression refs - precise); without it, resolution falls through to
      the guarded R2 name-token path.
    * Host identities per matched output stem come from
      ``inventory["meta"]["output_hosts"]`` (address-when-present else hostname).

    HONESTY RULE: unresolvable selectors are OMITTED; nothing derivable -> ``{}``
    (the caller stores NULL). Correlation is never invented, and no cloud call
    or subprocess happens here - only files already in the workspace are read.
    """
    refs: Dict[str, List[str]] = {}

    from services.spec_components import _parse_spec, has_cm_component, normalize_spec

    parsed = _parse_spec(spec)
    if not isinstance(parsed, dict):
        return refs
    components = has_cm_component(normalize_spec(parsed))

    selectors: List[str] = []
    for comp in components:
        targets = comp.get("targets")
        selector = targets.get("selector") if isinstance(targets, Mapping) else None
        if isinstance(selector, str) and selector.strip():
            selectors.append(selector.strip())
    if not selectors:
        return refs

    # Output bodies from the workspace's .tf sources (best effort: an unreadable
    # workspace degrades to the name-token path, never raises - post-apply
    # correlation is best-effort by doctrine; the pre-apply gate fails loud).
    bodies: Dict[str, str] = {}
    if work_dir:
        try:
            from services.output_contract import discover_tf_files, parse_output_blocks

            for path in discover_tf_files(Path(work_dir)):
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for name, body in parse_output_blocks(text):
                    bodies.setdefault(str(name), body)
        except Exception as exc:  # noqa: BLE001 - degradation, not failure
            logger.debug("target_refs: .tf discovery failed (%s); name-token path", exc)

    from services.output_contract import resolve_selector

    meta = inventory.get("meta") if isinstance(inventory, Mapping) else None
    output_hosts = meta.get("output_hosts") if isinstance(meta, Mapping) else None
    if not isinstance(output_hosts, Mapping):
        output_hosts = {}

    # Every stem that yielded hosts gets a (possibly EMPTY) body so resolution
    # always sees the full export surface: real bodies enable the precise R1
    # expression path; empty bodies fall through to resolve_selector's guarded
    # R2 name-token path (whole-token guarded) instead of resolving nothing.
    for stem in output_hosts:
        bodies.setdefault(str(stem), "")

    for selector in selectors:
        key = _base_selector_address(selector)
        if not key:
            continue
        hosts: List[str] = []
        for stem in resolve_selector(selector, bodies).matched:
            stem_hosts = output_hosts.get(stem)
            if not isinstance(stem_hosts, (list, tuple)):
                continue
            for identity in stem_hosts:
                ident = str(identity)
                if ident and ident not in hosts:
                    hosts.append(ident)
        if hosts:
            refs[key] = hosts

    if not refs:
        # Q1 decision: honesty made visible. Declared selectors that resolve to
        # nothing means this run will emit UNCORRELATED events - worth a WARNING
        # (never a failure; P3.1's pre-apply gate already fails loud).
        logger.warning(
            "cm target_refs: %s declared selector(s) resolved to nothing - "
            "drift events from this run will carry NULL correlation",
            len(selectors),
        )
    return refs


def inventory_summary(inventory: Any) -> Dict[str, Any]:
    """Small, loggable digest of an inventory (counts only, never addresses)."""
    if not isinstance(inventory, Mapping):
        return {"hosts": 0, "groups": 0}
    hosts = inventory.get("hosts")
    groups = inventory.get("groups")
    return {
        "hosts": len(hosts) if isinstance(hosts, (list, tuple)) else 0,
        "groups": len(groups) if isinstance(groups, (Mapping, list, tuple)) else 0,
    }
