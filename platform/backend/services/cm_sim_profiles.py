# SPDX-License-Identifier: MPL-2.0
"""CM-side simulation policy: three sandbox profiles for configuration management
(kanban t_fe8cd304, docs/CM-PLATFORM-DESIGN.md Feature 2).

This module is the CM twin of :mod:`services.sim_profiles` (OpenTofu side). It owns
the DECISION layer for "run this project's CM converge in a sandbox": which of the
three profiles applies, what a profile permits, how sandbox targets are named and
labelled, and how each tool's inventory file is rendered. Like its sibling it is
PURELY DETERMINISTIC (no LLM, no randomness), FAIL CLOSED (``apply_guard`` refuses
anything unexpected), HONEST (a non-mutating profile never claims to have
converged) and IMPORT-LIGHT (the database is touched lazily inside
:func:`resolve_policy`, so unit tests never need one).

The three profiles (vocabulary pinned by migration 057's CHECK constraint -
extend all three in the same breath):

* ``container-native`` - full sandbox: throwaway containers per node, real
  converge allowed (the ONLY mutating profile);
* ``tfstate-mirror``   - check/noop only: inventories mirrored from tfstate
  outputs, verification passes allowed, converges REFUSED;
* ``plan-only``        - lint/syntax only: nothing executes against nodes at all.

Public surface (used by routers/cm.py, the sandbox runner and the unit tests):
:data:`PROFILES`, :data:`PROFILE_INFO`, :data:`DEFAULT_IMAGE_BY_TOOL`,
:class:`CmSimPolicy`, :func:`resolve_policy`, :data:`TargetSpec`,
:func:`materialize_targets`, :func:`render_inventory`,
:class:`SimPolicyRefused`, :func:`apply_guard`, :func:`teardown_targets`,
:data:`SIM_REPORT_FILENAME`, :func:`build_sim_report`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: The three sandbox strategies. Mirrors migration 057's CHECK constraint on
#: ``projects.cm_sim_profile`` and the design doc's profile table - extend all
#: three together or the write-time pin and this module drift apart.
PROFILES = frozenset({"container-native", "tfstate-mirror", "plan-only"})

#: Profile a pre-migration / unset row falls back to (migration 057's column
#: DEFAULT is the same word; NULL means "not chosen yet").
DEFAULT_PROFILE = "container-native"

#: Per-profile metadata. ``fidelity`` states how much of reality the sandbox
#: reproduces; ``mutates`` states whether the profile may run a MUTATING
#: operation (a converge). Exactly one profile mutates - the rest are honest
#: check/lint lanes and :func:`apply_guard` enforces that with teeth.
PROFILE_INFO: Dict[str, Dict[str, Any]] = {
    "container-native": {
        "id": "container-native",
        "label": "Container-native sandbox",
        "fidelity": "high",
        "description": (
            "Throwaway containers stand in for the managed nodes; a real "
            "converge may run inside them."
        ),
        "mutates": True,
    },
    "tfstate-mirror": {
        "id": "tfstate-mirror",
        "label": "TF-state mirror",
        "fidelity": "medium",
        "description": (
            "Inventories mirrored from OpenTofu state outputs; check/noop "
            "verification only, converges are refused."
        ),
        "mutates": False,
    },
    "plan-only": {
        "id": "plan-only",
        "label": "Plan only",
        "fidelity": "low",
        "description": (
            "Lint / syntax validation only; nothing is executed against any "
            "node, sandboxed or real."
        ),
        "mutates": False,
    },
}

#: Configuration managers the sandbox can stage. Mirrors
#: ``services.cm_runner.SUPPORTED_CM_TYPES`` (kept local so importing this
#: policy module never drags the runner's stdlib-heavy import graph along).
SUPPORTED_CM_TOOLS: Tuple[str, ...] = ("ansible", "chef", "puppet")

#: Fallback tool when a project row predates ``projects.cm_tool`` (019) or
#: carries none. Ansible is the platform's most common CM and the cheapest
#: sandbox image, so it is the honest neutral default - never guessed silently
#: beyond this one documented slot.
DEFAULT_CM_TOOL = "ansible"

#: Puppet needs SSH for Bolt targets: ``bolt`` drives nodes over
#: ``transport: ssh``, so a puppet sandbox target must run an sshd. We choose
#: the linuxserver OpenSSH image because it is a widely mirrored, purpose-built
#: sshd container (key auth + sudo out of the box) designed exactly for "one
#: disposable SSH endpoint" workloads - unlike a plain OS image it has no
#: init/service surprises, and unlike a puppet-* image it adds nothing the
#: sandbox does not drive from outside. Pinned tag; refresh deliberately.
PUPPET_SSH_IMAGE = "lscr.io/linuxserver/openssh-server:latest"

#: Default sandbox image per tool. Ansible/chef targets need only a plain
#: Linux userland (the platform drives them from outside with ``docker run``,
#: same doctrine as services.cm_runner); puppet additionally needs sshd above.
#: NOTE: the ansible/chef sandbox NODE images are overridden to the pinned
#: runner images by routers/cm.py (converge-in-node, card t_a24f8311); these
#: entries remain the plain-node defaults. Puppet still documents the SSH story.
DEFAULT_IMAGE_BY_TOOL: Dict[str, str] = {
    "ansible": "ubuntu:24.04",
    "chef": "chef/chef:latest",
    "puppet": PUPPET_SSH_IMAGE,
}

#: Docker label carrying the session id - the filter key every sandbox
#: artefact is tagged with so :func:`teardown_targets` can find it again.
SESSION_LABEL = "iacgenie-session"
#: Docker label carrying the target role.
ROLE_LABEL = "iacgenie-role"

#: Literal prefix of every sandbox target name: ``iacgenie-sandbox-<session>-<idx>``.
TARGET_NAME_PREFIX = "iacgenie-sandbox-"

#: Hard bounds on how many sandbox nodes one session may materialise. Ten is
#: generous for a sandbox and keeps a runaway loop from minting a fleet.
MIN_TARGET_COUNT = 1
MAX_TARGET_COUNT = 10

#: Operations the guard understands. ``converge`` MUTATES; ``verify`` and
#: ``preview`` only LOOK. Anything else is refused (fail closed).
MUTATING_OPERATIONS = frozenset({"converge"})
LOOK_OPERATIONS = frozenset({"verify", "preview"})

#: Bolt inventory group name rendered for sandbox targets.
PUPPET_GROUP = "managed"
#: First TCP port the puppet SSH sandbox URIs occupy (one port per target).
PUPPET_SSH_PORT_BASE = 2200

#: Honest-report file written into the sandbox workspace (sibling of
#: ``services.sim_profiles.SIM_REPORT_FILENAME``).
SIM_REPORT_FILENAME = "cm_sim_report.json"

#: Identifier hygiene for session/project ids (same shape as cm_runner's).
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SimPolicyRefused(RuntimeError):
    """A simulation operation was refused by :func:`apply_guard`.

    Carries a machine-readable ``reason`` and the refused ``operation`` so the
    API layer can answer 409 with a legible message instead of a 500.
    """

    def __init__(self, reason: str, operation: str = "") -> None:
        self.reason = str(reason)
        self.operation = str(operation or "")
        super().__init__(self.reason)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class CmSimPolicy:
    """Resolved simulation posture for ONE project (DB intent + defaults)."""

    project_id: str
    cm_tool: str
    enabled: bool
    profile: str
    node_count: int = 1
    image: Optional[str] = None


@dataclass
class TargetSpec:
    """One sandbox node the runner should materialise (pure description)."""

    name: str
    image: str
    tool: str
    role: str = "node"
    labels: Dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Policy resolution (lazy DB import - unit tests never need a database)
# ---------------------------------------------------------------------------

#: Column order of the fallback raw-SQL project read (positional driver rows).
_PROJECT_ROW_COLUMNS = ("id", "cm_tool", "cm_sim_enabled", "cm_sim_profile")


def _as_mapping_row(row: Any) -> Optional[Dict[str, Any]]:
    """Normalise one driver row (mapping, tuple, ORM-ish) into a dict."""
    if row is None:
        return None
    if isinstance(row, Mapping):
        return dict(row)
    if isinstance(row, (list, tuple)):
        return {
            column: row[index] if index < len(row) else None
            for index, column in enumerate(_PROJECT_ROW_COLUMNS)
        }
    return {column: getattr(row, column, None) for column in _PROJECT_ROW_COLUMNS}


async def _fetch_project_row(adapter: Any, project_id: str) -> Optional[Dict[str, Any]]:
    """Read the projects row through whichever verb the adapter exposes.

    ORDER MATTERS. The simulation policy is per-PROJECT operator intent (what
    the owner elected in settings), NOT per-user data, so it must never be
    filtered by a caller identity. The production adapter's ``get_project``
    therefore requires ``(user_id, project_id)`` - a signature this resolver
    cannot satisfy (and should not try to). The raw-SQL ``execute_query`` path
    is the correct primary: it selects the policy columns by project id alone.

    ``get_project(project_id)`` is kept ONLY as a fallback for adapters (and
    test doubles) that expose a single-argument getter; a signature mismatch
    there degrades to ``None`` rather than raising, so the fail-closed default
    still applies.
    """
    if adapter is None:
        return None

    # Preferred: raw SQL by project id - no user scoping, works on the real
    # asyncpg-backed adapter.
    query = getattr(adapter, "execute_query", None)
    if callable(query):
        try:
            sql = (
                "SELECT id, cm_tool, cm_sim_enabled, cm_sim_profile "
                "FROM projects WHERE id = %(project_id)s"
            )
            result = query(sql, {"project_id": project_id})
            if hasattr(result, "__await__"):
                result = await result
            rows: Any = result
            fetch_all = getattr(result, "fetchall", None)
            if callable(fetch_all):
                rows = fetch_all()
            if isinstance(rows, (list, tuple)):
                return _as_mapping_row(rows[0]) if rows else None
            if rows is not None:
                return _as_mapping_row(rows)
        except Exception:  # noqa: BLE001 - degrade to the fallback below
            logger.warning(
                "cm sim policy raw-SQL lookup failed for %s; trying get_project",
                project_id,
                exc_info=True,
            )

    # Fallback: single-argument get_project (test doubles / simple adapters).
    getter = getattr(adapter, "get_project", None)
    if callable(getter):
        try:
            result = getter(project_id)
            if hasattr(result, "__await__"):
                result = await result
            return _as_mapping_row(result)
        except TypeError:
            # Signature mismatch (e.g. get_project(user_id, project_id)): the
            # caller identity is unknown here, so treat the row as absent and
            # let the fail-closed default apply.
            return None
    return None


async def resolve_policy(project_id: str) -> CmSimPolicy:
    """Resolve the CM simulation policy for ``project_id`` - FAIL CLOSED.

    The database contributes the operator intent (``cm_tool``,
    ``cm_sim_enabled``, ``cm_sim_profile`` from migration 057). Pre-migration
    rows simply lack the columns, which collapse to the safe defaults
    (disabled, ``container-native`` vocabulary slot, tool default). ANY DB
    problem collapses the same way - a policy lookup must never take the API
    down, and "unknown" must mean "off".

    An INVALID ``cm_sim_profile`` value is different: it is corrupt intent, so
    :class:`ValueError` is raised with an HTTP-ready detail instead of being
    papered over with a silent downgrade.

    ``db_provider`` is imported INSIDE the coroutine (the discipline
    :func:`services.sim_profiles.resolve_policy` documents) so unit tests can
    exercise this without a database.
    """
    pid = str(project_id or "").strip()
    if not pid:
        raise ValueError("project_id is required")

    row: Optional[Dict[str, Any]] = None
    try:
        from db.db_provider import db_provider  # noqa: PLC0415 - lazy by design

        row = await _fetch_project_row(getattr(db_provider, "adapter", None), pid)
    except Exception as exc:  # noqa: BLE001 - fail closed, never propagate
        logger.warning(
            "cm sim policy lookup failed for project %s (falling back to disabled): %s",
            pid,
            exc,
        )
        row = None

    if row is None:
        row = {}

    cm_tool = str(row.get("cm_tool") or "").strip().lower() or DEFAULT_CM_TOOL
    enabled = bool(row.get("cm_sim_enabled"))
    profile = str(row.get("cm_sim_profile") or DEFAULT_PROFILE).strip().lower()

    if profile not in PROFILES:
        # Corrupt intent surfaces loudly; the migration CHECK should have made
        # this unreachable, so reaching here means the pin was bypassed.
        raise ValueError(
            f"invalid cm_sim_profile {profile!r} for project {pid!r}; "
            f"expected one of: {', '.join(sorted(PROFILES))}"
        )

    policy = CmSimPolicy(
        project_id=pid,
        cm_tool=cm_tool,
        enabled=enabled,
        profile=profile,
        node_count=1,
        image=DEFAULT_IMAGE_BY_TOOL.get(cm_tool),
    )
    logger.info(
        "resolved cm sim policy project=%s tool=%s enabled=%s profile=%s",
        pid,
        cm_tool,
        enabled,
        profile,
    )
    return policy


# ---------------------------------------------------------------------------
# Target materialisation (pure - no docker here)
# ---------------------------------------------------------------------------


def _safe_session_id(session_id: Any) -> str:
    text = str(session_id or "").strip()
    if not _SAFE_ID.match(text):
        raise ValueError(f"unsafe session_id: {session_id!r}")
    return text


def materialize_targets(
    session_id: str,
    policy: CmSimPolicy,
    count: Optional[int] = None,
) -> List[TargetSpec]:
    """Describe the sandbox nodes for one session - PURE FUNCTION, no docker.

    Names follow the literal pattern ``iacgenie-sandbox-<session_id>-<index>``
    (zero-based index, matching :mod:`services.cm_inventory`'s synthetic
    ordinals), every target carries the ``iacgenie-session`` / ``iacgenie-role``
    labels so teardown can find them by filter, and the image comes from the
    policy or :data:`DEFAULT_IMAGE_BY_TOOL`. ``count`` defaults to
    ``policy.node_count`` and must land in ``[1, 10]``.
    """
    sid = _safe_session_id(session_id)
    tool = str(getattr(policy, "cm_tool", "") or "").strip().lower()
    if tool not in SUPPORTED_CM_TOOLS:
        raise ValueError(
            f"unsupported cm_tool {tool!r}; expected one of "
            f"{', '.join(SUPPORTED_CM_TOOLS)}"
        )

    if count is None:
        count = int(getattr(policy, "node_count", 1) or 1)
    if isinstance(count, bool) or not isinstance(count, int):
        raise ValueError(f"target count must be an integer (got {count!r})")
    if not (MIN_TARGET_COUNT <= count <= MAX_TARGET_COUNT):
        raise ValueError(
            f"target count {count} outside [{MIN_TARGET_COUNT}, {MAX_TARGET_COUNT}]"
        )

    image = str(getattr(policy, "image", None) or DEFAULT_IMAGE_BY_TOOL[tool])
    targets: List[TargetSpec] = []
    for index in range(count):
        targets.append(
            TargetSpec(
                name=f"{TARGET_NAME_PREFIX}{sid}-{index}",
                image=image,
                tool=tool,
                role="node",
                labels={SESSION_LABEL: sid, ROLE_LABEL: "node"},
            )
        )
    return targets


# ---------------------------------------------------------------------------
# Inventory rendering (pure string building; the caller writes the files)
# ---------------------------------------------------------------------------


def _coerce_targets(policy: Any, targets: Any) -> Tuple[List[TargetSpec], str]:
    """Validate (policy, targets) pair and echo the normalised tool name."""
    tool = str(getattr(policy, "cm_tool", "") or "").strip().lower()
    if tool not in SUPPORTED_CM_TOOLS:
        raise ValueError(
            f"unsupported cm_tool {tool!r}; expected one of "
            f"{', '.join(SUPPORTED_CM_TOOLS)}"
        )
    if not isinstance(targets, (list, tuple)) or not targets:
        raise ValueError("render_inventory requires at least one target")
    coerced: List[TargetSpec] = []
    for target in targets:
        if not isinstance(target, TargetSpec):
            raise ValueError(f"targets must be TargetSpec instances (got {type(target).__name__})")
        if not str(target.name or "").strip():
            raise ValueError("target name must not be empty")
        coerced.append(target)
    return coerced, tool


def _coerce_hosts_extra(hosts_extra: Any) -> List[str]:
    """Extra bare hostnames appended to every rendered dialect (or [])."""
    if hosts_extra is None:
        return []
    if isinstance(hosts_extra, str):
        hosts_extra = [hosts_extra]
    if not isinstance(hosts_extra, (list, tuple)):
        raise ValueError(f"hosts_extra must be a list of hostnames (got {type(hosts_extra).__name__})")
    cleaned: List[str] = []
    for entry in hosts_extra:
        text = str(entry or "").strip()
        if not text or any(char.isspace() for char in text):
            raise ValueError(f"invalid extra hostname: {entry!r}")
        cleaned.append(text)
    return cleaned


def _render_ansible_ini(names: Sequence[str]) -> str:
    """Ansible ``inventory.ini``: one ``[managed]`` group, localhost connection.

    The connection is ``local`` because converge runs INSIDE each node
    container itself (converge-in-node topology, card t_a24f8311) - the
    runner container has neither docker.sock nor the docker connection
    plugin. The ``[managed]`` group is unchanged.
    """
    lines: List[str] = ["[managed]"]
    lines.extend(f"{name} ansible_connection=local" for name in names)
    return "\n".join(lines) + "\n"


def _render_chef_attributes(policy: Any, targets: Sequence[TargetSpec], extra: Sequence[str]) -> str:
    """Chef ``attributes.json``: the node-attribute document chef-client reads."""
    nodes: List[Dict[str, str]] = [
        {"name": target.name, "role": target.role} for target in targets
    ]
    nodes.extend({"name": name, "role": "node"} for name in extra)
    payload = {
        "run_list": [],
        "iacgenie": {
            "cm_tool": policy.cm_tool,
            "profile": policy.profile,
            "project_id": policy.project_id,
            "nodes": nodes,
        },
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _render_puppet_yaml(names: Sequence[str]) -> str:
    """Bolt ``inventory.yaml``: localhost SSH URIs + one ``managed`` group.

    Built as a deterministic STRING (no YAML library): same inputs, byte-ident
    output. Each node gets ``localhost:<base+index>`` with ``transport: ssh``
    because Bolt reaches sandbox targets over SSH (see PUPPET_SSH_IMAGE).
    """
    lines: List[str] = ["---", "nodes:"]
    for index, name in enumerate(names):
        port = PUPPET_SSH_PORT_BASE + index
        lines.append(f"  - name: {name}")
        lines.append(f"    uri: localhost:{port}")
        lines.append("    config:")
        lines.append("      transport: ssh")
    lines.append("groups:")
    lines.append(f"  - name: {PUPPET_GROUP}")
    lines.append("    targets:")
    lines.extend(f"      - {name}" for name in names)
    lines.append("    config:")
    lines.append("      transport: ssh")
    return "\n".join(lines) + "\n"


def render_inventory(
    policy: CmSimPolicy,
    targets: Sequence[TargetSpec],
    hosts_extra: Optional[Sequence[str]] = None,
) -> str:
    """Return the inventory FILE CONTENT for the policy's tool dialect.

    Pure string building - the caller decides where the file lands
    (``inventory.ini`` / ``attributes.json`` / ``inventory.yaml``). Unknown
    tools, empty target lists and malformed extras all raise :class:`ValueError`
    (fail closed); ``hosts_extra`` appends operator-declared bare hostnames to
    every dialect.
    """
    coerced, tool = _coerce_targets(policy, targets)
    extra = _coerce_hosts_extra(hosts_extra)
    names = [target.name for target in coerced] + list(extra)

    if tool == "ansible":
        return _render_ansible_ini(names)
    if tool == "chef":
        return _render_chef_attributes(policy, coerced, extra)
    return _render_puppet_yaml(names)


# ---------------------------------------------------------------------------
# Guard (single choke point, fail closed)
# ---------------------------------------------------------------------------


def apply_guard(session_id: str, policy: CmSimPolicy, operation: str) -> None:
    """Refuse anything the simulation policy does not permit - raises or returns.

    Check order is deliberate and fixed: profile integrity, master switch,
    operation vocabulary, then the profile's mutation budget. Unknown operations
    are refused like unknown profiles: an unrecognised verb is an unbounded
    verb.
    """
    sid = str(session_id or "").strip()
    op = str(operation or "").strip().lower()

    profile = str(getattr(policy, "profile", "") or "")
    if profile not in PROFILES:
        raise SimPolicyRefused(
            f"unknown cm sim profile '{profile}' for session {sid}", operation=op
        )
    if not bool(getattr(policy, "enabled", False)):
        raise SimPolicyRefused(
            f"cm sandbox disabled for project '{policy.project_id}' "
            f"(set projects.cm_sim_enabled=true)",
            operation=op,
        )
    if op not in MUTATING_OPERATIONS | LOOK_OPERATIONS:
        raise SimPolicyRefused(
            f"unknown cm sim operation '{op}' for session {sid}", operation=op
        )
    if op in MUTATING_OPERATIONS and not PROFILE_INFO[profile]["mutates"]:
        raise SimPolicyRefused(
            f"profile '{profile}' permits check/preview only - refusing to "
            f"converge session {sid}",
            operation=op,
        )
    logger.debug("cm sim guard allowed session=%s operation=%s profile=%s", sid, op, profile)


# ---------------------------------------------------------------------------
# Teardown (argv-only subprocess; faults are swallowed and logged)
# ---------------------------------------------------------------------------


def _docker_binary() -> Optional[str]:
    # Delegate to the runner's resolver so BOTH hosts (spawn/teardown) agree on
    # the same binary - including the bridge-shim fallback. Lazy import avoids
    # an import cycle (cm_runner imports this module lazily, never at top level).
    from services.cm_runner import docker_binary  # noqa: PLC0415

    return docker_binary()


async def teardown_targets(session_id: str) -> int:
    """Remove every container labelled with this session; return how many went.

    Best-effort BY DESIGN: teardown runs after a run has already ended, so a
    missing docker binary or a failing CLI is logged and reported as ``0``
    rather than crashing the cleanup path. Every spawn is argv-only (never a
    shell), and the session id is validated first so the label filter can
    never carry injection-shaped content.
    """
    sid = _safe_session_id(session_id)
    binary = _docker_binary()
    if binary is None:
        logger.warning(
            "cm sim teardown: docker CLI not found - %d container(s) may leak "
            "for session %s",
            0,
            sid,
        )
        return 0
    try:
        listing = await asyncio.to_thread(
            subprocess.run,
            [binary, "ps", "-aq", "--filter", f"label={SESSION_LABEL}={sid}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if listing.returncode != 0:
            logger.warning(
                "cm sim teardown: 'docker ps' failed for session %s (exit %s): %s",
                sid,
                listing.returncode,
                (listing.stderr or "").strip()[:256],
            )
            return 0
        ids = (listing.stdout or "").split()
        if not ids:
            return 0
        removed = await asyncio.to_thread(
            subprocess.run,
            [binary, "rm", "-f", *ids],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        if removed.returncode != 0:
            logger.warning(
                "cm sim teardown: 'docker rm -f' failed for session %s (exit %s): %s",
                sid,
                removed.returncode,
                (removed.stderr or "").strip()[:256],
            )
            return 0
        count = len([line for line in (removed.stdout or "").splitlines() if line.strip()])
        logger.info("cm sim teardown: removed %d container(s) for session %s", count, sid)
        return count
    except Exception as exc:  # noqa: BLE001 - teardown never sinks its caller
        logger.warning("cm sim teardown faulted for session %s: %s", sid, exc)
        return 0


# ---------------------------------------------------------------------------
# Honest report
# ---------------------------------------------------------------------------


def build_sim_report(policy: CmSimPolicy, results: Sequence[Any]) -> Dict[str, Any]:
    """Assemble the honest sandbox report (written as :data:`SIM_REPORT_FILENAME`).

    Pure and deterministic: NO timestamp is embedded (unlike the tofu-side
    transformer, whose stamp is documented) so identical inputs yield
    byte-identical reports. ``results`` entries must be mappings - the report
    never launders non-results into plausible-looking rows.
    """
    if not isinstance(results, (list, tuple)):
        raise ValueError(f"results must be a list of mappings (got {type(results).__name__})")
    cleaned: List[Dict[str, Any]] = []
    for entry in results:
        if not isinstance(entry, Mapping):
            raise ValueError(f"each report entry must be a mapping (got {type(entry).__name__})")
        cleaned.append(dict(entry))

    profile = str(getattr(policy, "profile", "") or "")
    info = PROFILE_INFO.get(profile, {})
    return {
        "schema_version": 1,
        "generator": "services.cm_sim_profiles",
        "project_id": getattr(policy, "project_id", None),
        "cm_tool": getattr(policy, "cm_tool", None),
        "profile": profile,
        "fidelity": info.get("fidelity"),
        "mutates": bool(info.get("mutates", False)),
        "enabled": bool(getattr(policy, "enabled", False)),
        "node_count": int(getattr(policy, "node_count", 1) or 1),
        "image": getattr(policy, "image", None),
        "results": cleaned,
    }