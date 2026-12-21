# SPDX-License-Identifier: MPL-2.0
"""Argv-only configuration-management execution engine (EVOLUTION-PLAN F1.2).

The brain behind :mod:`routers.cm` and the ``celery_worker.cm_converge`` /
``celery_worker.cm_verify`` tasks. Everything here is SYNC-PURE PYTHON (no
FastAPI, no SQLAlchemy, no ORM): the same code path runs inside a Celery worker
and inside ``asyncio.to_thread`` from the API process, which is the only way a
single implementation can be trusted by two hosts.

WHAT ACTUALLY EXECUTES SOMETHING
--------------------------------
The runner images shipped by F1.1 (``infra/runner-images/``) are DELIBERATELY
dumb: the base image sleeps forever and carries no daemon, because the platform
drives them from outside with ``docker run``. This module is that driver:

1. :func:`resolve_image` maps ``ansible``/``chef``/``puppet`` onto a PINNED tag
   (``iacgenie-runner-cm-<tool>:<RUNNER_VERSION>``). Floating tags are never
   constructed here - the version comes from ``IACGENIE_RUNNER_VERSION`` or from
   ``infra/runner-images/versions.env``, the single source of truth.
2. :func:`prepare_workspace` renders the inventory/attribute files the tool
   expects into ``<CM_WORKSPACE_ROOT>/<project_id>/<binding_id>/``.
3. :func:`build_argv` produces the argument vector (defaults per tool+mode,
   optionally overridden by the binding, checked against a basename allowlist;
   F1.4 adds the ``preview`` MODE - an alias of the look-only vectors, because
   the mechanism-specific preview vectors live in :mod:`services.preview`).
4. :func:`run_stream` spawns ``docker run`` and streams merged output line by
   line while enforcing a hard wall-clock timeout.
5. :func:`execute_cm_run` ties it together and persists every transition to
   ``cm_runs`` (migration 017).
6. The SANDBOX lifecycle (kanban t_a4c75c79, docs/CM-PLATFORM-DESIGN.md
   Feature 2 'Container-as-Node Lifecycle') extends the same doctrines:
   :func:`spawn_node_containers` mints labelled throwaway node containers,
   :func:`teardown_sandbox_nodes` removes them by session label,
   :func:`render_sandbox_workspace` renders the per-tool inventory under
   ``<CM_WORKSPACE_ROOT>/sandbox/<session_id>/``, and :func:`sandbox_argv`
   reuses the converge/verify argv tables above. Every one of them is
   argv-only and unit-testable against a mocked docker CLI.

FOUR RULES THIS MODULE REFUSES TO BREAK
---------------------------------------
1. NO SHELL, EVER. Every spawn is an argv LIST (``subprocess`` with no shell
   interpretation anywhere). Project ids, binding ids, playbooks and argv
   overrides are therefore data, never syntax - the same doctrine
   :mod:`services.tofu_runner` documents for OpenTofu.
2. NEVER FAKE SUCCESS. A missing docker binary, a missing image or an
   unresolvable secret raises :class:`CmRuntimeError`; the caller records a
   FAILED run with a machine-readable error. There is no code path that returns
   ``exit_code == 0`` without having observed one. The same discipline extends
   to the tools INSIDE the image: a CLI the pinned runner image does not bundle
   raises :class:`CmCliUnavailable` BEFORE anything spawns, so the run is
   classified ``cli_unavailable:<program>`` instead of surfacing as an obscure
   ``exec: "...": executable file not found in $PATH`` from inside a throwaway
   container that dies seconds later.
3. SECRETS PASS THROUGH ENVIRONMENT, NEVER ARGV NOR LOGS. ``secret_ref`` is an
   OpenBao KV path; its VALUE reaches the container as a single ``CM_SECRET``
   environment variable (forwarded with a bare ``-e CM_SECRET`` so the plaintext
   never appears in the docker CLI argv visible to ``ps``) and is never logged.
4. HARD TIMERS KILL PROCESS GROUPS. ``docker run`` is spawned in its own session
   so a timeout can reap the whole group; a survivor holding the workspace open
   is a bug we refuse to inherit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Awaitable, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Configuration managers this platform can drive. Mirrors the CHECK constraint
#: added by migration 017 and the ``ARGW_ALLOWLIST`` keys below.
SUPPORTED_CM_TYPES = ("ansible", "chef", "puppet")

#: Pinned runner image families (tag suffix comes from versions.env / env var).
IMAGE_BY_TYPE: Dict[str, str] = {
    "ansible": "iacgenie-runner-cm-ansible",
    "chef": "iacgenie-runner-cm-chef",
    "puppet": "iacgenie-runner-cm-puppet",
}

#: argv BASENAME allowlists. A binding may replace the command vector, but the
#: program it starts must be one the corresponding runner image actually ships -
#: otherwise the failure mode is an exotic exec error inside a throwaway
#: container instead of a legible 422 at the API boundary. NOTE THAT THIS TABLE
#: IS POLICY, NOT INVENTORY: it says what a binding MAY REQUEST (an operator may
#: legitimately BYO-mount a licensed CLI), whereas :data:`IMAGE_BUNDLED_PROGRAMS`
#: below states what the pinned image DOES ship - the two are bridged by
#: :func:`ensure_cli_available`, never conflated.
ARGV_ALLOWLIST: Dict[str, frozenset] = {
    "ansible": frozenset({"ansible-playbook", "ansible", "ansible-lint", "ansible-galaxy"}),
    "chef": frozenset({"chef-client", "inspec", "cookstyle", "ohai", "chef-apply"}),
    # "facter" ships inside puppet-agent (infra/runner-images/cm-puppet/
    # Dockerfile) - the F1.4 puppet_facts preview mechanism invokes it.
    "puppet": frozenset({"bolt", "puppet", "librarian-puppet", "facter"}),
}

#: DEPLOYMENT REALITY, not policy: the executables each PINNED runner image
#: actually bundles today. Verified with ``command -v`` inside every
#: ``iacgenie-runner-cm-*:1.0.0`` image (December 2026) - the only method that
#: counts, because a gem being INSTALLED says nothing about an executable being
#: ON PATH. Contrast with :data:`ARGV_ALLOWLIST` above, which is what a binding
#: is PERMITTED to ask for: the delta between the two tables is a real,
#: disclosed capability gap (chef's inspec/knife, puppet's librarian-puppet),
#: and :func:`ensure_cli_available` polices it so a missing CLI can never
#: surface as an obscure ``exec: "...": executable file not found in $PATH``
#: emitted by a container that is torn down milliseconds later. Refresh this
#: table whenever a runner-image pin moves - it is an observation, so it ages.
IMAGE_BUNDLED_PROGRAMS: Dict[str, frozenset] = {
    "ansible": frozenset({"ansible-playbook", "ansible", "ansible-lint", "ansible-galaxy"}),
    # chef: inspec/knife ABSENT BY DESIGN - library-only image (card t_7b5f8634):
    # chef 19.x removed knife (chef/chef#15847); inspec 7.x gems ship no executable.
    # See infra/runner-images/cm-chef/LICENSE-README.md «The CLI gap».
    "chef": frozenset({"chef-client", "chef-apply", "cookstyle", "ohai"}),
    # puppet: librarian-puppet is NOT bundled in the pinned puppet-agent image.
    "puppet": frozenset({"bolt", "puppet", "facter"}),
}

#: Default argv vectors, split by whether the mode MUTATES (converge) or only
#: LOOKS (verify / dry-run).
_CONVERGE_ARGV: Dict[str, List[str]] = {
    "ansible": ["ansible-playbook", "site.yml", "-i", "inventory.ini"],
    "chef": ["chef-client", "--once", "--json-attributes", "attributes.json"],
    "puppet": ["bolt", "plan", "run", "iacgenie_configure"],
}

_LOOK_ARGV: Dict[str, List[str]] = {
    # Chef HAS NO NATIVE NOOP. Running the real converge with a dry-run flag is
    # impossible, so the honest substitute is an InsSpec profile preflight: it
    # proves the profiles parse and report, and NOTHING MORE. Callers must never
    # present a chef "dry-run" as a simulated apply.
    "ansible": ["ansible-playbook", "site.yml", "-i", "inventory.ini", "--check", "--diff"],
    "chef": ["inspec", "exec", "profiles"],
    "puppet": ["bolt", "plan", "show", "--noop"],
}

#: Wall-clock budgets per run kind (seconds), overridable through the env.
TIMEOUT_ENV_BY_KIND: Dict[str, str] = {
    "converge": "CM_CONVERGE_TIMEOUT_SECONDS",
    "verify": "CM_VERIFY_TIMEOUT_SECONDS",
    "dry-run": "CM_DRY_RUN_TIMEOUT_SECONDS",
    "preview": "CM_PREVIEW_TIMEOUT_SECONDS",
}

TIMEOUT_DEFAULTS_BY_KIND: Dict[str, int] = {
    "converge": 1800,
    "verify": 900,
    "dry-run": 300,
    "preview": 300,
}

#: Run statuses written to ``cm_runs.status`` (migration 017 CHECK).
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"

#: Terminal event kinds understood by :func:`execute_cm_run`'s ``on_event``.
EVENT_LOG = "log"
EVENT_COMPLETE = "complete"
EVENT_FAILED = "failed"

#: Retained output per run. ``run_stream`` keeps a generous ring (live viewers
#: need context) while ``cm_runs.log_tail`` stores a smaller durable residue.
OUTPUT_CAP_BYTES = 256 * 1024
LOG_TAIL_BYTES = 64 * 1024

#: Log-event throttling: flush when EITHER threshold trips, whichever comes
#: first, so a chatty converge cannot flood Redis but a quiet one still shows up.
LOG_FLUSH_LINES = 20
LOG_FLUSH_SECONDS = 0.25

#: Identifier hygiene: project/binding ids and rendered file names.
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: Docker image tag hygiene (RUNNER_VERSION is quoted in versions.env).
_SAFE_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: Fallback pin used ONLY when versions.env is unreadable; the file is the
#: source of truth and this is announced in the logs when it bites.
_FALLBACK_RUNNER_VERSION = "1.0.0"

#: Environment variables forwarded into the runner container. Forwarded with a
#: BARE ``-e NAME`` so docker pulls the value from the CLI's own environment -
#: the secret never becomes part of the argv vector visible in ``ps``.
FORWARDED_ENV_KEYS = ("CM_SECRET",)

#: Upper bound on INLINE playbook content (``config["playbook_content"]``).
#: Generated playbooks are small; accepting megabytes would let one binding fill
#: a workspace, so oversized content is refused loudly instead of written.
MAX_INLINE_PLAYBOOK_BYTES = 1024 * 1024

#: File name the inline/generated playbook is materialised as.
SITE_PLAYBOOK_FILENAME = "site.yml"

#: Puppet manifest file name (card T5): puppet manifests are .pp files and
#: `puppet parser validate` / `puppet apply` target them by extension, so a
#: puppet binding materialises its manifest HERE instead of site.yml. The
#: content ladder (repo > inline > pointer) is IDENTICAL for every tool.
SITE_MANIFEST_FILENAME = "site.pp"

#: Where a binding's HOST LIST came from (migration 024). ``tofu_outputs`` is
#: the F1.2/F1.3 behaviour (hosts extracted from the OpenTofu state by
#: :mod:`services.cm_inventory`); ``manual`` means an operator typed them in
#: Settings and they are stored VERBATIM in ``cm_bindings.inventory``. Both
#: modes RENDER the same way - the label records provenance, not a second
#: renderer, so a manual binding can never silently diverge from a derived one.
INVENTORY_MODES = ("tofu_outputs", "manual")
DEFAULT_INVENTORY_MODE = "tofu_outputs"

#: Playbook file NAMES probed inside a bound repository, in preference order.
#: The ladder itself (with the optional subdirectory and the repository stem) is
#: built by :func:`repo_playbook_paths` and shared with ``POST /repo-check``.
REPO_PLAYBOOK_FILENAMES = ("site.yml", "playbook.yml")

#: Ref a bound repository is read from when the binding names no branch.
DEFAULT_REPO_BRANCH = "main"

#: Grace period after SIGKILL while we drain whatever the dying process wrote.
_KILL_GRACE_SECONDS = 2.0

#: Poll slice for the reader-thread pump (bounds timeout latency).
_POLL_SLICE_SECONDS = 0.25


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class CmRuntimeError(RuntimeError):
    """The execution substrate is unavailable (no docker, no image, no secret).

    Raised BEFORE anything is claimed to have run. Callers translate this into a
    failed run row plus a 503 ``RUNTIME_UNAVAILABLE`` - never a synthetic success.
    """


class CmCliUnavailable(CmRuntimeError):
    """The pinned runner image does not bundle the CLI this argv would start.

    Subclasses :class:`CmRuntimeError` on purpose: the substrate is missing, so
    the run is FAILED (never faked) and the API answers 409 rather than a
    validation 422 - the argv WAS legal, the image simply cannot honour it.
    """

    def __init__(self, cm_type: str, program: str) -> None:
        self.cm_type = str(cm_type or "").strip().lower()
        self.program = str(program or "").strip()
        if self.cm_type == "chef":
            # Honest explanation, because "not found" alone invites the wrong
            # conclusion ("fix the PATH") when the truth is licensing/upstream.
            message = (
                "The pinned chef runner image bundles the chef/inspec gem "
                f"LIBRARIES only - '{self.program}' has no executable in it. Upstream "
                "chef 19.x removed knife (chef/chef#15847) and inspec 7.x gems "
                "ship no CLI, so this is neither a broken PATH nor a bad binding. "
                "Supply a licensed CLI through the operator-managed BYO channel "
                "(mounted artefact / Chef Workstation) or change this binding's "
                "argv to a program the image really ships; details: "
                "infra/runner-images/cm-chef/LICENSE-README.md («The CLI gap»). "
                "The platform will not fake a preview from a CLI that cannot run."
            )
        else:
            message = (
                f"'{self.program}' is not bundled in the pinned {self.cm_type} "
                "runner image, so this argv could never execute. Adjust the "
                "binding's argv to a program the image ships, or refresh the "
                "runner image pin if the CLI is expected to be there."
            )
        super().__init__(message)


class CmArgvRejected(ValueError):
    """A binding-supplied argv vector violated :data:`ARGV_ALLOWLIST`."""


class CmBindingRejected(ValueError):
    """Unsafe identifier or path traversal in a binding definition."""


# ---------------------------------------------------------------------------
# Image + version resolution
# ---------------------------------------------------------------------------


def versions_env_path() -> Path:
    """Locate ``<repo>/infra/runner-images/versions.env``.

    Walks up from this file so the layout survives packaging quirks (container
    trees, editable installs) and falls back to the documented
    ``parents[3]`` position for the in-repo checkout.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "infra" / "runner-images" / "versions.env"
        if candidate.is_file():
            return candidate
    return here.parents[3] / "infra" / "runner-images" / "versions.env"


def parse_runner_version(path: Path) -> Optional[str]:
    """Pull ``RUNNER_VERSION="x.y.z"`` out of a shell-sourceable env file.

    Comments and unrelated keys are ignored; quotes are stripped. ``None`` when
    the file is missing or the pin is absent - callers decide the fallback.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() != "RUNNER_VERSION":
            continue
        cleaned = value.strip().strip("\"'").strip()
        return cleaned or None
    return None


def runner_version() -> str:
    """Pin used for every runner image reference.

    Priority: ``IACGENIE_RUNNER_VERSION`` (explicit operator override, validated
    so a stray shell metacharacter cannot smuggle itself into an image ref) ->
    ``RUNNER_VERSION`` from ``infra/runner-images/versions.env`` -> the documented
    fallback. Malformed overrides RAISE rather than silently retagging the fleet.
    """
    override = (os.getenv("IACGENIE_RUNNER_VERSION") or "").strip()
    if override:
        if not _SAFE_TAG.match(override):
            raise ValueError(
                f"IACGENIE_RUNNER_VERSION ({override!r}) is not a usable image tag"
            )
        return override

    parsed = parse_runner_version(versions_env_path())
    if parsed:
        if not _SAFE_TAG.match(parsed):
            raise ValueError(
                f"RUNNER_VERSION in versions.env ({parsed!r}) is not a usable image tag"
            )
        return parsed

    logger.warning(
        "RUNNER_VERSION unresolved (env unset, versions.env unreadable) - "
        "falling back to %s",
        _FALLBACK_RUNNER_VERSION,
    )
    return _FALLBACK_RUNNER_VERSION


def resolve_image(cm_type: str) -> str:
    """``<iacgenie-runner-cm-<tool>>:<pinned-version>`` for a supported tool.

    Raises :class:`ValueError` for anything outside :data:`SUPPORTED_CM_TYPES`:
    guessing an image name would mean executing whatever happens to be cached
    locally under a plausible tag.
    """
    key = str(cm_type or "").strip().lower()
    if key not in IMAGE_BY_TYPE:
        raise ValueError(
            f"unsupported cm_type {cm_type!r}; expected one of "
            f"{', '.join(SUPPORTED_CM_TYPES)}"
        )
    return f"{IMAGE_BY_TYPE[key]}:{runner_version()}"


#: Sandbox NODE images (card t_a24f8311): each is the pinned runner image
#: EXTENDED at build time with ``USER root`` + an offline nginx apt-cache
#: (``apt-get install --download-only nginx``) so a converge can genuinely
#: install a package with NO network. Built from infra/runner-images/
#: sandbox-node-<tool>/Dockerfile; see CM-CONVERGENCE-ARCHITECTURE.md.
SANDBOX_NODE_IMAGE_BY_TOOL: Dict[str, str] = {
    "ansible": "iacgenie-sandbox-node-ansible:latest",
    "chef": "iacgenie-sandbox-node-chef:latest",
    "puppet": "iacgenie-sandbox-node-puppet:latest",
}


def resolve_sandbox_node_image(cm_type: str) -> str:
    """The tool-capable sandbox NODE image for ``cm_type`` (root + apt-cache).

    Same fail-closed vocabulary rule as :func:`resolve_image`: an unknown tool
    raises instead of guessing a tag.
    """
    key = str(cm_type or "").strip().lower()
    if key not in SANDBOX_NODE_IMAGE_BY_TOOL:
        raise ValueError(
            f"unsupported cm_type {cm_type!r}; expected one of "
            f"{', '.join(sorted(SANDBOX_NODE_IMAGE_BY_TOOL))}"
        )
    return SANDBOX_NODE_IMAGE_BY_TOOL[key]


#: Converge-in-node LOCAL argv vectors (card t_a24f8311). These run INSIDE the
#: node container against a localhost inventory - deliberately DIFFERENT from
#: the binding-style :data:`_CONVERGE_ARGV` / :data:`_LOOK_ARGV` tables (which
#: target remote hosts via bolt plans / chef-client --once and need a broker).
#: Sandbox verify re-runs the same converge command: converging twice is
#: idempotent and proves the managed state actually holds, which is the honest
#: substitute for a native noop (chef has none; ansible --check cannot be
#: trusted offline for cache-installed packages).
_SANDBOX_CONVERGE_ARGV: Dict[str, List[str]] = {
    "ansible": ["ansible-playbook", "site.yml", "-i", "inventory.ini"],
    "chef": ["chef-apply", "recipe.rb"],
    "puppet": ["puppet", "apply", "--detailed-exitcodes", "site.pp"],
}

_SANDBOX_VERIFY_ARGV: Dict[str, List[str]] = {
    # verify == converge command re-run (idempotent proof) for all three tools.
    "ansible": ["ansible-playbook", "site.yml", "-i", "inventory.ini"],
    "chef": ["chef-apply", "recipe.rb"],
    "puppet": ["puppet", "apply", "--detailed-exitcodes", "site.pp"],
}


def timeout_for_kind(kind: str) -> int:
    """Wall-clock budget for a run kind (env-overridable, always >= 1 second)."""
    key = str(kind or "").strip().lower()
    env_name = TIMEOUT_ENV_BY_KIND.get(key, "")
    raw = os.getenv(env_name, "") if env_name else ""
    try:
        value = int(str(raw).strip()) if str(raw).strip() else TIMEOUT_DEFAULTS_BY_KIND[key]
    except (KeyError, TypeError, ValueError):
        value = TIMEOUT_DEFAULTS_BY_KIND.get(key, TIMEOUT_DEFAULTS_BY_KIND["converge"])
    return max(1, value)


# ---------------------------------------------------------------------------
# Inventory / workspace rendering
# ---------------------------------------------------------------------------


def _safe_component(value: Any, label: str) -> str:
    """Validate a path component (project id, binding id, group name)."""
    text = str(value or "").strip()
    if not _SAFE_COMPONENT.match(text) or text in {".", ".."}:
        raise CmBindingRejected(f"unsafe {label}: {value!r}")
    return text


def _host_field(host: Mapping[str, Any], *keys: str) -> Optional[str]:
    for key in keys:
        raw = host.get(key)
        if raw in (None, ""):
            continue
        return str(raw)
    return None


def _as_group_names(raw: Any) -> List[str]:
    """Accept ``["web"]``, ``"web,dns"``, ``{"web": true}`` or ``[]``."""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, Mapping):
        return [str(item) for item in raw.keys() if str(item).strip()]
    if isinstance(raw, Iterable):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def normalize_hosts(inventory: Any) -> List[Dict[str, Any]]:
    """Flatten a binding inventory into ``[{hostname,address,port,user,groups}]``.

    Tolerant of the shapes people actually paste (``{"hosts": [...]}``, a bare
    list, ``{"nodes": [...]}``) and of key spelling variants, because an
    inventory is operator-authored YAML/JSON. Unknown fields stay UNKNOWN
    (``None``) - this function never invents addresses or users.
    """
    raw_hosts: Any = []
    group_index: Dict[str, List[str]] = {}

    if isinstance(inventory, Mapping):
        declared_groups = inventory.get("groups")
        if isinstance(declared_groups, Mapping):
            for group, members in declared_groups.items():
                names: List[str] = []
                if isinstance(members, Mapping):
                    names = [str(item) for item in members.values() if isinstance(item, str)]
                    nested = members.get("hosts")
                    if isinstance(nested, Iterable) and not isinstance(nested, (str, bytes)):
                        names.extend(str(item) for item in nested)
                elif isinstance(members, Iterable) and not isinstance(members, (str, bytes)):
                    names.extend(str(item) for item in members)
                elif isinstance(members, str):
                    names.extend(part.strip() for part in members.split(","))
                group_index[str(group)] = [name for name in names if name]
        raw_hosts = inventory.get("hosts") or inventory.get("nodes") or []
    elif isinstance(inventory, (list, tuple)):
        raw_hosts = list(inventory)

    if not isinstance(raw_hosts, (list, tuple)):
        return []

    hosts: List[Dict[str, Any]] = []
    seen: Dict[str, Dict[str, Any]] = {}
    for entry in raw_hosts:
        if isinstance(entry, str):
            entry = {"hostname": entry}
        if not isinstance(entry, Mapping):
            continue
        hostname = _host_field(entry, "hostname", "name", "node_name", "host")
        if not hostname:
            continue
        port_raw = _host_field(entry, "port", "ssh_port")
        try:
            port = int(port_raw) if port_raw else None
        except (TypeError, ValueError):
            port = None
        groups = _as_group_names(entry.get("groups"))
        normalized = {
            "hostname": hostname,
            "address": _host_field(entry, "address", "ip", "host_address"),
            "port": port,
            "user": _host_field(entry, "user", "username", "ssh_user"),
            "groups": groups,
        }
        previous = seen.get(hostname)
        if previous is not None:
            # Merge rather than duplicate: the same node listed twice (once per
            # group) is ONE target, not two.
            for field in ("address", "port", "user"):
                if previous.get(field) in (None, "") and normalized.get(field) not in (None, ""):
                    previous[field] = normalized[field]
            previous["groups"] = list(dict.fromkeys(previous["groups"] + normalized["groups"]))
            continue
        seen[hostname] = normalized
        hosts.append(normalized)

    # Fold the groups MAP into host records so consumers see one truth.
    for group, members in group_index.items():
        for member in members:
            target = seen.get(member)
            if target is None:
                continue
            if group not in target["groups"]:
                target["groups"].append(group)
    return hosts


def filter_inventory_for_target(
    inventory: Any, target_host: str
) -> List[Dict[str, Any]]:
    """Hosts whose hostname OR address equals ``target_host`` (normalized order).

    Empty/blank ``target_host`` returns the FULL normalized inventory - the
    caller decides whether that is acceptable; this function never refuses.
    Equality is CASE-SENSITIVE on purpose: an operator naming one host means
    THAT host, and a fuzzy match would converge a neighbour nobody asked about.
    """
    wanted = str(target_host or "").strip()
    kept: List[Dict[str, Any]] = []
    for host in normalize_hosts(inventory):
        if not wanted:
            kept.append(host)
            continue
        if wanted == str(host.get("hostname") or "") or wanted == str(host.get("address") or ""):
            kept.append(host)
    return kept


def _render_ini(hosts: Sequence[Mapping[str, Any]]) -> str:
    """Ansible INI inventory (hostvars inline, then one stanza per group)."""
    lines: List[str] = ["[all]"]
    for host in hosts:
        tokens = [str(host.get("hostname"))]
        if host.get("address"):
            tokens.append(f"ansible_host={host['address']}")
        if host.get("port"):
            tokens.append(f"ansible_port={host['port']}")
        if host.get("user"):
            tokens.append(f"ansible_user={host['user']}")
        lines.append(" ".join(tokens))

    grouped: Dict[str, List[str]] = {}
    for host in hosts:
        for group in host.get("groups") or []:
            grouped.setdefault(str(group), []).append(str(host.get("hostname")))
    for group, members in grouped.items():
        lines.append("")
        lines.append(f"[{group}]")
        lines.extend(members)
    return "\n".join(lines).rstrip("\n") + "\n"


def _render_bolt_inventory(hosts: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Bolt target inventory (``nodes`` + ``groups``), the Puppet-native shape."""
    nodes: List[Dict[str, Any]] = []
    grouped: Dict[str, List[str]] = {}
    for host in hosts:
        hostname = str(host.get("hostname"))
        user = host.get("user") or "opc"
        address = host.get("address") or hostname
        port = host.get("port")
        uri = f"ssh://{user}@{address}" + (f":{port}" if port else "")
        nodes.append({"name": hostname, "uri": uri})
        for group in host.get("groups") or []:
            grouped.setdefault(str(group), []).append(hostname)
    return {
        "nodes": nodes,
        "groups": [
            {"name": name, "targets": members, "config": {"transport": "ssh"}}
            for name, members in grouped.items()
        ],
    }


def _resolve_inside(root: Path, relative: str) -> Path:
    """Resolve ``relative`` under ``root`` and refuse anything escaping it."""
    candidate = (root / relative).resolve()
    root_resolved = root.resolve()
    if not candidate.is_relative_to(root_resolved):
        raise CmBindingRejected(
            f"path escapes the CM workspace: {relative!r}"
        )
    return candidate


# ---------------------------------------------------------------------------
# Repository coordinates (F1.5) - shared with routers.cm by import
# ---------------------------------------------------------------------------


def repo_slug(url: Any) -> str:
    """``owner/repo`` out of any clone URL the platform accepts, else ``''``.

    Understands BOTH spellings a forge hands out - ``https://host/team/repo.git``
    and the SCP-style ``git@host:team/repo.git`` - and nothing else. Extra path
    segments past the pair are dropped (a forge serves the repository, not the
    tree beneath it); anything unparseable yields ``''`` so the caller answers a
    structured rejection instead of querying a nonsense slug.
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        remainder = raw.split("://", 1)[1]
        path_part = remainder.split("/", 1)[1] if "/" in remainder else ""
    elif "@" in raw:
        # git@host:owner/repo(.git) - the colon separates host from path.
        after_user = raw.split("@", 1)[1]
        path_part = after_user.split(":", 1)[1] if ":" in after_user else after_user
    else:
        path_part = raw
    path_part = path_part.strip().strip("/")
    if path_part.lower().endswith(".git"):
        path_part = path_part[:-4]
    segments = [segment for segment in path_part.split("/") if segment][:2]
    return "/".join(segments)


def repo_playbook_paths(repo_subdir: Any, repo_url: Any = "") -> List[str]:
    """Ordered candidate playbook paths for a bound repository (blanks skipped).

    Ladder (F1.5)::

        [<subdir>/]site.yml
        [<subdir>/]playbook.yml
        [<subdir>/]<repository-stem>.yml      (only when a stem exists)
        site.yml                              (always-last repo-root fallback)

    Duplicates collapse and empty segments vanish, so a binding with no
    subdirectory probes ``site.yml`` ONCE. This function is the single definition
    of "which file counts as the playbook": ``POST /api/cm/{pid}/repo-check``
    probes exactly this ladder, so a green check in Settings predicts the
    converge instead of guessing at it.
    """
    prefix = str(repo_subdir or "").strip().strip("/")
    stem = repo_slug(repo_url).rsplit("/", 1)[-1]
    names = list(REPO_PLAYBOOK_FILENAMES)
    if stem:
        names.append(f"{stem}.yml")

    candidates = [f"{prefix}/{name}" if prefix else name for name in names]
    candidates.append(SITE_PLAYBOOK_FILENAME)

    ordered: List[str] = []
    seen = set()
    for candidate in candidates:
        cleaned = "/".join(segment for segment in candidate.split("/") if segment)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        ordered.append(cleaned)
    return ordered


def _run_coroutine_blocking(factory: Callable[[], Awaitable[Any]]) -> Any:
    """Await ONE coroutine from synchronous code, wherever that code runs.

    :func:`prepare_workspace` is sync-pure by contract (it runs inside
    ``asyncio.to_thread`` from the API AND directly inside the async Celery
    executor), while :mod:`services.gitea_client` is async. Rather than fork the
    forge client, this bridges the two: when NO loop is running on this thread
    ``asyncio.run`` owns it outright; when one IS running (the executor path) the
    coroutine hops to a single worker thread that brings its own loop. Blocking
    here is intentional and bounded - each forge request carries its own timeout
    inside :mod:`services.gitea_client`.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cm-repo-fetch") as pool:
        return pool.submit(lambda: asyncio.run(factory())).result()


async def _fetch_first_present(forge: Any, slug: str, branch: str, paths: Sequence[str]) -> Optional[str]:
    """First non-empty body among ``paths``, or ``None`` when none is readable."""
    for candidate in paths:
        content = await forge.fetch_raw(slug, branch, candidate)
        if str(content or "").strip():
            return str(content)
    return None


def _materialize_bound_repository(binding: Mapping[str, Any], workspace: Path) -> bool:
    """Write the bound repository's playbook into ``workspace``; report success.

    Returns ``False`` when the binding names no repository (the overwhelmingly
    common case - nothing about existing behaviour changes). ``True`` only after
    a playbook BODY has been fetched and written.

    FAILURE IS LOUD ON PURPOSE. A binding that declares ``repo_url`` promised its
    playbooks live THERE; silently falling back to locally generated content
    would converge something the user never reviewed. Import faults, transport
    faults and "none of the candidate paths exist" therefore all raise
    :class:`CmBindingRejected`, which callers surface as a FAILED run
    (``argv_rejected:`` classification) rather than a quiet substitute.
    """
    repo_url = str(binding.get("repo_url") or "").strip()
    if not repo_url:
        return False

    slug = repo_slug(repo_url)
    if not slug:
        raise CmBindingRejected(
            f"repo_url {repo_url!r} does not name an owner/repository"
        )
    branch = str(binding.get("repo_branch") or "").strip() or DEFAULT_REPO_BRANCH
    paths = repo_playbook_paths(binding.get("repo_subdir"), repo_url)

    try:
        from services import gitea_client  # noqa: PLC0415 - lazy by design

        content = _run_coroutine_blocking(
            lambda: _fetch_first_present(gitea_client, slug, branch, paths)
        )
    except CmBindingRejected:
        raise
    except Exception as exc:  # noqa: BLE001 - a forge fault is a rejected binding
        raise CmBindingRejected(
            f"could not read {slug}@{branch} from the forge: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    if content is None:
        raise CmBindingRejected(
            f"repository {slug}@{branch} carries none of: {', '.join(paths)}"
        )

    (workspace / SITE_PLAYBOOK_FILENAME).write_bytes(content.encode("utf-8"))
    logger.info(
        "materialised playbook for binding %s from %s@%s (%s bytes)",
        binding.get("id") or binding.get("binding_id"),
        slug,
        branch,
        len(content),
    )
    return True


def _make_runner_writable(workspace: Path) -> None:
    """Make a rendered workspace writable by the RUNNER container's uid.

    The backend renders workspaces as ``appuser`` (uid 999); the pinned runner
    images execute as ``runner`` (uid 1001 - infra/runner-images/base/
    Dockerfile). A bind mount preserves NUMERIC ownership, so a default 0755
    workspace leaves the runner read-only - and every CM tool wants to write
    HOME-scoped scratch inside the mount (ansible's ``$HOME/.ansible/tmp``,
    bolt's ``~/.puppetlabs``, ...). Without this grant the run dies with a bare
    ``[Errno 13] Permission denied`` from deep inside the tool, long after the
    workspace was announced as rendered (kanban t_82e140a3).

    ``0o1777`` (world rwx + STICKY) is the minimal grant that fixes this
    without handing the runner tampering power over rendered content: the
    sticky bit restricts delete/rename INSIDE the directory to the file owner,
    the directory owner (the backend) and root - so the runner can create its
    own scratch tree but cannot remove or replace the inventory/playbooks the
    backend rendered. Rendered FILES stay 0644 (owner-write only), so the
    runner cannot mutate them either.

    Fails LOUDLY when the directory is not ours to chmod (foreign ownership,
    exotic filesystem): a workspace the runner cannot write is a converge that
    WILL fail with a confusing tool-internal error, so refusing here beats
    discovering it thirty seconds later inside the container.
    """
    try:
        os.chmod(workspace, 0o1777)
    except OSError as exc:
        raise CmRuntimeError(
            f"cannot make CM workspace {workspace} runner-writable "
            f"(chmod 1777 failed: {exc}) - the runner container (uid 1001) "
            "would be unable to write its scratch tree inside the mount"
        ) from exc


def prepare_workspace(project_id: str, binding: Mapping[str, Any]) -> Path:
    """Materialise the files a runner container needs, then return its path.

    Layout: ``<CM_WORKSPACE_ROOT>/<project_id>/<binding_id>/`` containing

    * ``inventory.ini``   - ansible (rendered from ``binding['inventory']``),
    * ``attributes.json`` - chef   (``binding['config']['extra_vars']``),
    * ``inventory.json``  - puppet/bolt (same hosts, Bolt dialect),
    * ``site.yml``        - sourced in STRICT precedence order (F1.5):

      1. ``binding['repo_url']`` - the bound repository's playbook, fetched
         through :mod:`services.gitea_client` along the shared candidate ladder
         (:func:`repo_playbook_paths`). A binding that DECLARES a repository
         converges from it and from nothing else: a forge that cannot be read,
         or a repository carrying none of the candidates, raises
         :class:`CmBindingRejected` instead of quietly substituting local
         content the user never reviewed.
      2. ``binding['config']['playbook_content']`` - inline text (F1.3: the
         pipeline stages fetch generated playbook bodies and hand them over),
         capped at :data:`MAX_INLINE_PLAYBOOK_BYTES`. Wins over a bare pointer -
         it is the newer truth - but only for bindings WITHOUT a repository.
      3. ``binding['config']['playbook']`` - a path INSIDE the rendered
         directory (absolute paths and ``../`` traversals are rejected with
         :class:`CmBindingRejected`).

    ``inventory_mode`` (``tofu_outputs`` / ``manual``, migration 024) does NOT
    change what is rendered: both modes render ``binding['inventory']``. The
    column records WHERE those hosts came from, and pretending otherwise would
    mean maintaining two renderers for one fact.

    Idempotent by design: rerunning overwrites, so a repaired binding converges
    on the next attempt instead of wedging on a stale file.
    """
    project = _safe_component(project_id, "project_id")
    binding_id = _safe_component(binding.get("id") or binding.get("binding_id"), "binding_id")

    root = Path(os.getenv("CM_WORKSPACE_ROOT", "/workspace/sandboxes/cm")).expanduser()
    workspace = root / project / binding_id
    workspace.mkdir(parents=True, exist_ok=True)
    # The runner container (uid 1001) must be able to write its scratch tree
    # inside this mount - see _make_runner_writable for the uid-mismatch story.
    _make_runner_writable(workspace)

    inventory = binding.get("inventory") or {}
    config = binding.get("config") or {}
    cm_type = str(binding.get("cm_type") or "").strip().lower()
    hosts = normalize_hosts(inventory)

    if cm_type == "ansible":
        (workspace / "inventory.ini").write_text(_render_ini(hosts), encoding="utf-8")
    elif cm_type == "chef":
        extra_vars = config.get("extra_vars")
        if not isinstance(extra_vars, Mapping):
            extra_vars = {}
        (workspace / "attributes.json").write_text(
            json.dumps(dict(extra_vars), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    elif cm_type == "puppet":
        (workspace / "inventory.json").write_text(
            json.dumps(_render_bolt_inventory(hosts), indent=2) + "\n", encoding="utf-8"
        )
    else:
        raise CmBindingRejected(
            f"unsupported cm_type {binding.get('cm_type')!r}; expected one of "
            f"{', '.join(SUPPORTED_CM_TYPES)}"
        )

    # F1.5: a repository-bound binding sources its playbook from the forge and
    # stops here - see _materialize_bound_repository for why the alternatives
    # are deliberately NOT consulted as a fallback.
    if _materialize_bound_repository(binding, workspace):
        return workspace

    # Card T5 (decision 9): puppet manifests carry the .pp extension; every
    # other tool keeps the historical site.yml name.
    manifest_name = (
        SITE_MANIFEST_FILENAME if cm_type == "puppet" else SITE_PLAYBOOK_FILENAME
    )
    destination = workspace / manifest_name
    inline_playbook = config.get("playbook_content")
    wrote_inline = False
    if isinstance(inline_playbook, str) and inline_playbook.strip():
        encoded = inline_playbook.encode("utf-8")
        if len(encoded) > MAX_INLINE_PLAYBOOK_BYTES:
            # Refuse rather than truncate: a half-written playbook that exits 0
            # is worse than an honest failure.
            logger.warning(
                "binding inline playbook is %s bytes (> %s) - ignoring it",
                len(encoded),
                MAX_INLINE_PLAYBOOK_BYTES,
            )
        else:
            destination.write_bytes(encoded)
            wrote_inline = True

    playbook = str(config.get("playbook") or "").strip()
    if playbook and not wrote_inline:
        source = _resolve_inside(workspace, playbook)
        if source.is_file():
            if source != destination:
                destination.write_bytes(source.read_bytes())
        else:
            # The binding named a playbook that is not in the workspace yet.
            # Rendering an empty placeholder would let a converge "succeed"
            # against nothing, so say so out loud instead.
            logger.warning(
                "binding playbook %r not present in workspace %s - skipping copy",
                playbook,
                workspace,
            )
    elif playbook and wrote_inline:
        logger.debug(
            "binding carries both inline playbook content and pointer %r - "
            "using the inline content",
            playbook,
        )

    return workspace


# ---------------------------------------------------------------------------
# Sandbox lifecycle - container-as-node (kanban t_a4c75c79)
# ---------------------------------------------------------------------------
#
# Converge-in-node topology (card t_a24f8311): the design doc's Feature 2
# throwaway containers ARE the nodes, spawned FROM the pinned runner image
# with the sandbox workspace mounted at /workspace - each node converges
# ITSELF (the rendered inventory says ``ansible_connection=local``).
# converge/verify run INSIDE the node via :func:`sandbox_exec` (argv-only
# ``docker exec``), and teardown removes by session label unchanged. Nothing
# here breaks the module's two hard doctrines: argv-only spawns (never a
# shell) and no faked success (a docker fault surfaces as
# :class:`CmRuntimeError`, a name conflict as a clear error - never a silent
# reuse).

#: Subdirectory of ``CM_WORKSPACE_ROOT`` holding per-session sandbox workspaces.
SANDBOX_WORKSPACE_DIRNAME = "sandbox"

#: Inventory file name per tool, matching what each tool's argv table expects.
SANDBOX_INVENTORY_FILENAMES: Dict[str, str] = {
    "ansible": "inventory.ini",
    "chef": "attributes.json",
    "puppet": "inventory.yaml",
}

#: Keep-alive command for node containers: the platform drives them from
#: outside (same doctrine as the runner images), so the only job of a node is
#: to stay up. ``sleep infinity`` is the portable no-op that does exactly that.
NODE_KEEPALIVE_ARGV: List[str] = ["sleep", "infinity"]

#: Per-spawn wall clock for ``docker run -d`` (seconds). Container creation is
#: fast; this only exists so a wedged daemon cannot hang a session forever.
_SPAWN_TIMEOUT_SECONDS = 60


def spawn_node_containers(
    session_id: str,
    policy: Any,
    workspace: Optional[Path] = None,
) -> List[str]:
    """Create one labelled node container per materialised target; return names.

    Converge-in-node (card t_a24f8311): nodes spawn FROM the pinned runner
    image (policy.image set by the caller to :func:`resolve_image`), so each
    node bundles the tool CLI and can converge ITSELF. When ``workspace`` is
    given it is mounted at ``/workspace`` - that is where the rendered
    inventory and playbooks live, which is what makes it possible for the
    tool to converge INSIDE the node (see :func:`sandbox_exec`). Each spawn is
    the argv-only vector::

        [docker, run, -d, --name, NAME,
         --label, iacgenie-session=<sid>, --label, iacgenie-role=node,
         (-v WS:/workspace -w /workspace), IMAGE, sleep, infinity]

    Targets come from :func:`services.cm_sim_profiles.materialize_targets`
    (imported LAZILY - the policy module must never be dragged into an import
    cycle with this runner). Labels are what make teardown possible: every
    artefact carries the session id so :func:`teardown_sandbox_nodes` can find
    it again by filter. The first target's image is preflighted BEFORE any
    container is created, so a missing image never leaves a partial fleet.

    IDEMPOTENCE IS DELIBERATELY REFUSED: if a container with the same name
    already exists, ``docker run`` fails and this raises
    :class:`CmRuntimeError` naming the conflicting container. Silently reusing
    a stale node would mean converging against whatever state that container
    was left in - the honest answer is to fail and let the operator (or a
    teardown call) clear the name.

    Raises :class:`CmRuntimeError` when the docker CLI is missing, the image
    is absent, or any spawn fails - never a partial-success list without an
    explanation.
    """
    from services import cm_sim_profiles  # noqa: PLC0415 - lazy, avoids import cycle

    binary = docker_binary()
    if binary is None:
        raise CmRuntimeError(
            "docker CLI not found on PATH (set DOCKER_BIN) - sandbox nodes cannot start"
        )

    targets = cm_sim_profiles.materialize_targets(session_id, policy)
    if not targets:
        return []  # defensive: nothing to spawn, and nothing to preflight
    _preflight_image(binary, targets[0].image)

    spawned: List[str] = []
    for target in targets:
        command = [
            binary,
            "run",
            "-d",
            "--name",
            target.name,
            "--label",
            f"{cm_sim_profiles.SESSION_LABEL}={session_id}",
            "--label",
            f"{cm_sim_profiles.ROLE_LABEL}={target.role}",
        ]
        if workspace is not None:
            command += ["-v", f"{workspace}:/workspace", "-w", "/workspace"]
        # Air-gap doctrine: sandbox nodes converge from the image's OFFLINE
        # apt-cache and must never reach the network — a reachable net would
        # let a converge paper over a missing cache entry instead of failing
        # honestly (the runtime images are built for exactly this).
        command += ["--network", "none"]
        command += [
            target.image,
            *NODE_KEEPALIVE_ARGV,
        ]
        try:
            completed = subprocess.run(  # noqa: S603 - argv list, no shell
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=_SPAWN_TIMEOUT_SECONDS,
            )
        except FileNotFoundError as exc:
            raise CmRuntimeError(f"docker CLI not executable at {binary!r}") from exc
        except subprocess.TimeoutExpired as exc:
            raise CmRuntimeError(
                f"'docker run' for node '{target.name}' timed out after "
                f"{_SPAWN_TIMEOUT_SECONDS}s - container runtime unhealthy"
            ) from exc
        if completed.returncode != 0:
            detail = (completed.stderr or "").strip()[:256]
            message = (
                f"sandbox node '{target.name}' failed to start (exit "
                f"{completed.returncode})"
            )
            if "already in use" in detail or "Conflict" in detail:
                message += (
                    f" - a container named '{target.name}' ALREADY EXISTS; "
                    "refusing to silently reuse it (stale state is not a node). "
                    "Tear the session down first."
                )
            if detail:
                message += f": {detail}"
            raise CmRuntimeError(message)
        spawned.append(target.name)
        logger.info("cm sandbox: spawned node container %s (%s)", target.name, target.image)
    return spawned


async def teardown_sandbox_nodes(session_id: str) -> int:
    """Remove every sandbox node for ``session_id``; return how many went.

    Thin wrapper over :func:`services.cm_sim_profiles.teardown_targets` (the
    single implementation of label-filtered removal - one truth, one place).
    Faults are LOGGED, not re-raised: teardown runs after a run has ended, and
    a cleanup failure must never mask the outcome it is cleaning up after.
    """
    from services import cm_sim_profiles  # noqa: PLC0415 - lazy, avoids import cycle

    try:
        removed = await cm_sim_profiles.teardown_targets(session_id)
    except Exception as exc:  # noqa: BLE001 - teardown never sinks its caller
        logger.warning(
            "cm sandbox teardown faulted for session %s: %s", session_id, exc
        )
        return 0
    logger.info("cm sandbox: tore down %d node container(s) for session %s", removed, session_id)
    return removed


def render_sandbox_workspace(
    session_id: str,
    policy: Any,
    project_id: Optional[str] = None,
    playbooks: Optional[Mapping[str, Mapping[str, str]]] = None,
) -> Path:
    """Render the sandbox inventory into ``<ROOT>/sandbox/<session_id>/``.

    Same ``CM_WORKSPACE_ROOT`` pattern as :func:`prepare_workspace`, but under
    a per-session ``sandbox/`` subdirectory so binding workspaces and sandbox
    workspaces never collide. The inventory filename follows the tool
    (:data:`SANDBOX_INVENTORY_FILENAMES`): ``inventory.ini`` (ansible),
    ``attributes.json`` (chef), ``inventory.yaml`` (puppet) - the exact names
    the tool's argv vectors reference.

    ``playbooks`` is an OPTIONAL mapping ``tool -> filename -> content``. When
    given, each entry is written verbatim into the workspace; when absent, NO
    code files are invented - binding repository materialisation stays
    :func:`prepare_workspace`'s job, and a sandbox that fabricates playbooks
    would converge something nobody reviewed.

    Returns the workspace path (directories created as needed). Idempotent:
    rerunning overwrites, mirroring :func:`prepare_workspace`.
    """
    from services import cm_sim_profiles  # noqa: PLC0415 - lazy, avoids import cycle

    sid = str(session_id or "").strip()
    if not cm_sim_profiles._SAFE_ID.match(sid):  # noqa: SLF001 - shared hygiene rule
        raise CmBindingRejected(f"unsafe session_id: {session_id!r}")

    root = Path(os.getenv("CM_WORKSPACE_ROOT", "/workspace/sandboxes/cm")).expanduser()
    workspace = root / SANDBOX_WORKSPACE_DIRNAME / sid
    workspace.mkdir(parents=True, exist_ok=True)
    # Same uid grant as the binding path: ansible/bolt/chef write HOME-scoped
    # scratch ($HOME/.ansible/tmp, ~/.puppetlabs, ...) into the mounted
    # workspace, and the runner runs as uid 1001, not the backend's 999.
    _make_runner_writable(workspace)

    targets = cm_sim_profiles.materialize_targets(sid, policy)
    tool = str(getattr(policy, "cm_tool", "") or "").strip().lower()
    inventory_name = SANDBOX_INVENTORY_FILENAMES.get(tool)
    if inventory_name is None:
        raise CmBindingRejected(
            f"unsupported cm_tool {tool!r}; expected one of "
            f"{', '.join(sorted(SANDBOX_INVENTORY_FILENAMES))}"
        )
    content = cm_sim_profiles.render_inventory(policy, targets)
    (workspace / inventory_name).write_text(content, encoding="utf-8")

    for tool_name, files in (playbooks or {}).items():
        if str(tool_name).strip().lower() != tool:
            continue  # entries for other tools are not this workspace's business
        if not isinstance(files, Mapping):
            raise CmBindingRejected(
                f"playbook entries for {tool_name!r} must be a filename->content mapping"
            )
        for filename, body in files.items():
            name = str(filename or "").strip()
            if not name or "/" in name or "\\" in name or name.startswith("."):
                raise CmBindingRejected(f"unsafe playbook filename: {filename!r}")
            if not isinstance(body, str):
                raise CmBindingRejected(f"playbook {name!r} content must be a string")
            encoded = body.encode("utf-8")
            if len(encoded) > MAX_INLINE_PLAYBOOK_BYTES:
                raise CmBindingRejected(
                    f"playbook {name!r} is {len(encoded)} bytes (> "
                    f"{MAX_INLINE_PLAYBOOK_BYTES}); refusing to write it"
                )
            (workspace / name).write_bytes(encoded)

    logger.info(
        "cm sandbox: rendered %s workspace for session %s (project=%s, %d node(s))",
        workspace,
        sid,
        project_id or getattr(policy, "project_id", "?"),
        len(targets),
    )
    return workspace


def sandbox_argv(tool: str, mode: str) -> List[str]:
    """The argv vector a sandbox run uses for ``tool`` + ``mode``.

    Sandbox runs are CONVERGE-IN-NODE (card t_a24f8311): the command executes
    INSIDE the node container against a localhost inventory, so these vectors
    come from the dedicated :data:`_SANDBOX_CONVERGE_ARGV` /
    :data:`_SANDBOX_VERIFY_ARGV` tables - NOT the binding-style remote tables
    (:data:`_CONVERGE_ARGV` / :data:`_LOOK_ARGV`) which target remote hosts via
    bolt plans / chef-client and need a broker. No override hook here: sandbox
    argv is policy, not binding intent.
    """
    key = str(tool or "").strip().lower()
    if key not in _SANDBOX_CONVERGE_ARGV:
        raise ValueError(
            f"unsupported cm_type {tool!r}; expected one of "
            f"{', '.join(SUPPORTED_CM_TYPES)}"
        )
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in {"converge", "verify", "dry-run", "preview"}:
        raise ValueError(f"unknown cm run mode {mode!r}")
    table = _SANDBOX_VERIFY_ARGV if normalized_mode in {"verify", "dry-run", "preview"} else _SANDBOX_CONVERGE_ARGV
    return list(table[key])


# ---------------------------------------------------------------------------
# argv construction
# ---------------------------------------------------------------------------


def _basename(program: str) -> str:
    """Executable name of an argv slot, tolerating ``./tool`` spellings."""
    text = str(program).strip()
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    if "\\" in text:
        text = text.rsplit("\\", 1)[-1]
    return text.lstrip(".")


def validate_argv(cm_type: str, argv: Sequence[Any]) -> List[str]:
    """Check a caller-supplied argv vector against the tool allowlist.

    Returns the sanitised vector (plain ``str`` items). Anything suspicious -
    empty vector, non-string slot, embedded NUL/newline, or a program whose
    basename is not shipped by this tool's runner image - raises
    :class:`CmArgvRejected`. Because spawning is argv-only (never a shell),
    quoting games are structurally impossible; this guard is about RUNNING THE
    TOOL YOU SAID YOU WOULD, not about shell injection.
    """
    key = str(cm_type or "").strip().lower()
    allowed = ARGV_ALLOWLIST.get(key)
    if allowed is None:
        raise CmArgvRejected(
            f"unsupported cm_type {cm_type!r}; expected one of "
            f"{', '.join(SUPPORTED_CM_TYPES)}"
        )
    if not isinstance(argv, (list, tuple)) or not argv:
        raise CmArgvRejected("config.argv must be a non-empty list of strings")

    cleaned: List[str] = []
    for slot in argv:
        if not isinstance(slot, str):
            raise CmArgvRejected(f"config.argv entries must be strings (got {slot!r})")
        if "\x00" in slot or "\n" in slot or "\r" in slot:
            raise CmArgvRejected("config.argv entries must not contain control characters")
        cleaned.append(slot)

    program = _basename(cleaned[0])
    if program not in allowed:
        raise CmArgvRejected(
            f"'{program}' is not permitted for {key} bindings; allowed programs: "
            f"{', '.join(sorted(allowed))}"
        )
    return cleaned


def build_argv(
    cm_type: str,
    mode: str,
    workspace: Path,
    override_argv: Optional[Sequence[Any]] = None,
) -> List[str]:
    """Argument vector for one run, relative to the rendered workspace.

    =================  ==========================================================
    mode               meaning
    =================  ==========================================================
    ``converge``       mutate reality (apply the playbook / client run)
    ``verify``         look only (check-mode, inspec preflight, bolt show --noop)
    ``dry-run``        same vector as ``verify`` - see the CHEF caveat below
    ``preview``        same vector as ``verify`` (F1.4); the mechanism-specific
                       preview vectors come from :mod:`services.preview`, never
                       from this table
    =================  ==========================================================

    ``override_argv`` replaces the default vector when the binding supplies
    ``config.argv``; the FIRST slot's basename must appear in
    :data:`ARGV_ALLOWLIST` for the tool, otherwise :class:`CmArgvRejected`.

    CHEF CAVEAT (do not soften this in reviews or UI copy): chef has no native
    noop, so a chef ``verify``/``dry-run`` is an InsSpec PROFILE PREFLIGHT, not a
    simulation of the apply. Claiming otherwise would be a lie with blast radius.

    ``workspace`` is accepted for symmetry/logging (the container mounts it at
    ``/workspace`` and inherits it as the working directory); argv entries are
    workspace-relative and therefore identical on host and inside the container.
    """
    del workspace  # documented for symmetry; argv is workspace-relative by design
    key = str(cm_type or "").strip().lower()
    if key not in IMAGE_BY_TYPE:
        raise ValueError(
            f"unsupported cm_type {cm_type!r}; expected one of "
            f"{', '.join(SUPPORTED_CM_TYPES)}"
        )
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in {"converge", "verify", "dry-run", "preview"}:
        raise ValueError(f"unknown cm run mode {mode!r}")

    if override_argv is None:
        table = _CONVERGE_ARGV if normalized_mode == "converge" else _LOOK_ARGV
        return list(table[key])
    return validate_argv(key, override_argv)


def missing_cli_program(cm_type: str, argv: Sequence[Any]) -> Optional[str]:
    """Basename of argv[0] when the pinned image does NOT bundle it, else None.

    Deliberately QUIET about everything it cannot judge: an unsupported
    ``cm_type`` or an empty/non-list argv yields ``None`` because callers
    reject those earlier (``build_argv`` / ``validate_argv``) and this helper
    must never invent a rejection of its own. Only a KNOWN tool with a KNOWN
    bundled-program manifest gets an opinion.
    """
    key = str(cm_type or "").strip().lower()
    bundled = IMAGE_BUNDLED_PROGRAMS.get(key)
    if bundled is None:
        return None
    if not isinstance(argv, (list, tuple)) or not argv:
        return None
    program = _basename(str(argv[0]))
    return None if program in bundled else program


def ensure_cli_available(cm_type: str, argv: Sequence[Any]) -> None:
    """Raise :class:`CmCliUnavailable` when argv[0]'s program is not bundled.

    Called BEFORE any container is spawned (both in :func:`run_stream` and in
    :func:`execute_cm_run`): discovering the gap here costs microseconds,
    discovering it inside the container costs a misleading exec error and a
    wasted lifecycle. Silent - like :func:`missing_cli_program` - when the tool
    or the manifest is unknown.
    """
    program = missing_cli_program(cm_type, argv)
    if program is not None:
        raise CmCliUnavailable(cm_type, program)


def _tool_for_image(image: str) -> Optional[str]:
    """Reverse-map an image ref onto a tool via IMAGE_BY_TYPE family prefixes.

    Exact-family matches and ``family:tag`` refs resolve; ANYTHING ELSE
    (third-party images, registries, digests of unrelated software) returns
    ``None`` and is therefore NOT policed here - refusing somebody else's image
    on the strength of OUR manifest would be presumption, not protection.
    """
    candidate = str(image or "")
    for tool, family in IMAGE_BY_TYPE.items():
        if candidate == family or candidate.startswith(family + ":"):
            return tool
    return None


# ---------------------------------------------------------------------------
# Streaming execution
# ---------------------------------------------------------------------------


def _bridge_shim_path() -> Optional[Path]:
    """Path to the bundled docker-CLI bridge shim, or ``None`` when absent.

    The shim (``utils/docker_bridge_shim.py``) lets the CM sandbox drive a
    remote docker-exec bridge sidecar on hosts where the backend container has
    no local docker CLI (non-root, no socket). It is SELF-GATING: only an
    environment that deliberately deployed the shim gets bridge mode; every
    other host keeps the historical ``None`` -> "docker CLI not found" path.
    """
    candidate = Path(__file__).resolve().parent.parent / "utils" / "docker_bridge_shim.py"
    return candidate if candidate.exists() else None


def docker_binary() -> Optional[str]:
    """Absolute path to the docker CLI honoured by ``DOCKER_BIN`` (or ``None``).

    Resolution order:
      1. An explicit ``DOCKER_BIN`` when it resolves (on PATH or an executable
         file). An explicit value that points nowhere is treated as "no
         preference" and falls through - a stale/placeholder ``DOCKER_BIN``
         must not mask a working local CLI or bridge.
      2. A local ``docker`` on PATH.
      3. The bundled bridge shim, when present (remote docker-exec bridge).
    """
    explicit = os.getenv("DOCKER_BIN", "").strip()
    if explicit:
        found = shutil.which(explicit)
        if found:
            return found
        if os.path.isfile(explicit) and os.access(explicit, os.X_OK):
            return explicit
    local = shutil.which("docker")
    if local:
        return local
    shim = _bridge_shim_path()
    if shim is not None and shim.exists() and os.access(shim, os.X_OK):
        return str(shim)
    return None


def _preflight_image(binary: str, image: str) -> None:
    """Fail fast when the pinned runner image is not present locally.

    Without this probe a typo'd tag surfaces as an ambiguous docker pull error
    AFTER the workspace was prepared. Here it is a crisp
    :class:`CmRuntimeError` naming the tag that is missing.
    """
    probe = [binary, "image", "inspect", image]
    try:
        completed = subprocess.run(  # noqa: S603 - argv list, no shell
            probe,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise CmRuntimeError(f"docker CLI not executable at {binary!r}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CmRuntimeError(
            f"'docker image inspect {image}' timed out - container runtime unhealthy"
        ) from exc
    if completed.returncode != 0:
        raise CmRuntimeError(
            f"runner image '{image}' is not available locally "
            f"(build it with scripts/build-runner-images.sh); "
            f"auto-pulling is deliberately disabled"
        )


def _child_environment(extra: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """Environment for the docker CLI: inherited process env plus our additions."""
    env = dict(os.environ)
    for key, value in (extra or {}).items():
        env[str(key)] = str(value)
    return env


def _forward_flags(env: Mapping[str, str]) -> List[str]:
    """Bare ``-e NAME`` flags for whitelisted variables present in ``env``.

    Bare form = docker reads the value from ITS OWN environment, so a secret
    never enters the argv vector that ``ps aux`` prints.
    """
    flags: List[str] = []
    for key in FORWARDED_ENV_KEYS:
        if env.get(key) not in (None, ""):
            flags.extend(["-e", key])
    return flags


def _kill_process_group(process: "subprocess.Popen[Any]") -> None:
    """SIGKILL the whole session started by ``start_new_session=True``."""
    try:
        os.killpg(os.getpgid(process.pid), 9)  # noqa: S603 - our own child group
    except (ProcessLookupError, PermissionError, AttributeError, OSError):
        # Already gone, or the platform gave us no group handle: fall back.
        try:
            process.kill()
        except Exception:  # noqa: BLE001 - teardown is best effort
            logger.debug("could not terminate cm runner process %s", process.pid)


def _drain_into(queue: "Queue[Any]", channel: str, stream: Any) -> None:
    """Reader-thread body: push lines (then an ``end`` marker) onto the queue."""
    try:
        for line in stream:
            queue.put(("line", channel, line))
    except Exception as exc:  # noqa: BLE001 - a broken pipe ends the stream
        logger.debug("cm runner %s stream ended: %s", channel, exc)
    finally:
        queue.put(("end", channel, None))


def run_stream(
    image: str,
    argv: Sequence[str],
    cwd: Path,
    env: Optional[Mapping[str, str]] = None,
    timeout_seconds: int = 300,
    on_line: Optional[Callable[[str, str], None]] = None,
) -> Dict[str, Any]:
    """Execute ``docker run`` and stream its merged output. INVOCATION CONTRACT:

    * argv-only: ``[docker, run, --rm, -v <cwd>:/workspace, -w, /workspace,
      <image>, *argv]``. No ``shell=True`` anywhere in this module, so nothing
      interpolated is ever interpreted by a command interpreter.
    * stdout and stderr are captured on SEPARATE pipes purely so each streamed
      line can be labelled honestly (``"stdout"`` / ``"stderr"``).
    * a hard wall clock kills the process GROUP on expiry (``timed_out=True``).
    * at most :data:`OUTPUT_CAP_BYTES` of output is retained.

    Returns ``{'exit_code': int|None, 'timed_out': bool, 'output_tail': str}``.
    Raises :class:`CmRuntimeError` when the docker CLI or the pinned image is
    missing - i.e. before anything claims to have run - and
    :class:`CmCliUnavailable` (also a :class:`CmRuntimeError`) when the pinned
    runner image does not bundle argv[0]'s program. Both happen BEFORE the
    container exists, so a missing tool is never reported as a run outcome.
    """
    binary = docker_binary()
    if binary is None:
        raise CmRuntimeError(
            "docker CLI not found on PATH (set DOCKER_BIN) - the configuration-"
            "management runner cannot start"
        )
    _preflight_image(binary, image)

    # Policy vs reality, in that order: the allowlist said the binding MAY ask
    # for this program; only the image knows whether it is THERE. Unknown image
    # families fall through unpolicied (see _tool_for_image).
    tool = _tool_for_image(image)
    if tool is not None:
        ensure_cli_available(tool, argv)

    command = [
        binary,
        "run",
        "--rm",
        "-v",
        f"{Path(cwd)}:/workspace",
        "-w",
        "/workspace",
    ]
    child_env = _child_environment(env)
    command.extend(_forward_flags(child_env))
    command.append(image)
    command.extend(str(slot) for slot in argv)

    started = time.monotonic()
    deadline = started + max(1, int(timeout_seconds))

    process = subprocess.Popen(  # noqa: S603 - argv list, no shell, no interpolation
        command,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=child_env,
        start_new_session=True,
    )

    queue: "Queue[Any]" = Queue()
    readers = [
        threading.Thread(
            target=_drain_into,
            args=(queue, channel, stream),
            name=f"cm-stream-{channel}",
            daemon=True,
        )
        for channel, stream in (("stdout", process.stdout), ("stderr", process.stderr))
    ]
    for reader in readers:
        reader.start()

    open_streams = len(readers)
    tail: Deque[str] = deque()
    tail_size = 0
    timed_out = False

    def _accept(channel: str, raw: str) -> None:
        nonlocal tail_size
        line = raw.rstrip("\r\n")
        tail.append(line)
        tail_size += len(line) + 1
        while tail_size > OUTPUT_CAP_BYTES and tail:
            tail_size -= len(tail.popleft()) + 1
        if on_line is not None:
            try:
                on_line(channel, line)
            except Exception as exc:  # noqa: BLE001 - observers never break a run
                logger.debug("cm log observer failed (%s): %s", channel, exc)

    try:
        while True:
            remaining = deadline - time.monotonic()
            try:
                kind, channel, payload = queue.get(True, min(_POLL_SLICE_SECONDS, max(remaining, 0.01)))
            except Empty:
                if open_streams <= 0:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    logger.warning(
                        "cm runner '%s' exceeded %ss - killing process group",
                        image,
                        timeout_seconds,
                    )
                    _kill_process_group(process)
                    # Give the dying children a moment to flush what they wrote.
                    grace_deadline = time.monotonic() + _KILL_GRACE_SECONDS
                    while time.monotonic() < grace_deadline:
                        try:
                            kind, channel, payload = queue.get(True, _POLL_SLICE_SECONDS)
                        except Empty:
                            continue
                        if kind == "line":
                            _accept(channel, str(payload))
                        else:
                            open_streams -= 1
                            if open_streams <= 0:
                                break
                    break
                continue

            if kind == "line":
                _accept(channel, str(payload))
                continue
            open_streams -= 1
            if open_streams <= 0:
                break
    finally:
        for reader in readers:
            reader.join(timeout=_KILL_GRACE_SECONDS)

    exit_code: Optional[int] = process.wait()
    output_tail = "\n".join(tail)
    if len(output_tail.encode("utf-8", "replace")) > OUTPUT_CAP_BYTES:
        output_tail = output_tail[-OUTPUT_CAP_BYTES:]

    return {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "output_tail": output_tail,
    }


def sandbox_exec(
    container_name: str,
    argv: Sequence[str],
    timeout_seconds: int = 300,
    user: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute ``docker exec`` inside an ALREADY-SPAWNED sandbox node.

    The converge-in-node topology (card t_a24f8311) drives converge/verify
    INSIDE the node container through the same docker face (:func:`docker_binary`
    resolves the real CLI or the bridge shim) instead of reaching it over a
    connection plugin. Returns the same ``{'exit_code', 'timed_out',
    'output_tail'}`` shape as :func:`run_stream`.

    Raises :class:`CmRuntimeError` when the docker CLI is missing, and
    :class:`CmBindingRejected` on unsafe names/users - fail closed, never a
    fabricated success.
    """
    binary = docker_binary()
    if binary is None:
        raise CmRuntimeError(
            "docker CLI not found on PATH (set DOCKER_BIN) - sandbox exec cannot start"
        )

    name = str(container_name or "").strip()
    if not name or any(char in name for char in " \n\t"):
        raise CmBindingRejected(f"unsafe container name: {container_name!r}")

    u = ""
    if user:
        u = str(user).strip()
        if u not in {"root", "0"}:
            raise CmBindingRejected(f"exec user not allowed: {user!r}; expected 'root'")

    command = [binary, "exec"]
    if u:
        command += ["-u", u]
    command.append(name)
    command.extend(str(slot) for slot in argv)

    try:
        completed = subprocess.run(  # noqa: S603 - argv list, no shell
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=max(1, int(timeout_seconds)),
        )
    except FileNotFoundError as exc:
        raise CmRuntimeError(f"docker CLI not executable at {binary!r}") from exc
    except subprocess.TimeoutExpired:
        return {
            "exit_code": None,
            "timed_out": True,
            "output_tail": f"sandbox exec on '{name}' timed out after {timeout_seconds}s",
        }

    output_tail = (completed.stdout or "") + (completed.stderr or "")
    if len(output_tail.encode("utf-8", "replace")) > OUTPUT_CAP_BYTES:
        output_tail = output_tail[-OUTPUT_CAP_BYTES:]

    return {
        "exit_code": completed.returncode,
        "timed_out": False,
        "output_tail": output_tail,
    }


# ---------------------------------------------------------------------------
# Database seam (lazy + duck-typed, exactly like routers/budget.py)
# ---------------------------------------------------------------------------


def _adapter() -> Optional[Any]:
    """Live DB adapter or ``None`` when this process has no database.

    Duck-typed on ``execute_query`` / ``execute_command`` so fakes and real
    drivers alike satisfy it, and lazy so importing this module never drags a
    database driver into a worker that does not need one.
    """
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to "no db"
        logger.debug("db_provider unavailable - cm runner has no persistence")
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def _execute(
    adapter: Any,
    sql: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    write: bool = False,
) -> Any:
    """Run one statement through whichever verb the adapter exposes.

    Verb preference mirrors :mod:`routers.budget`: WRITES go through
    ``execute_command`` when the adapter offers it, reads through
    ``execute_query``. Either may return a plain value or an awaitable.
    """
    preferred = "execute_command" if write else "execute_query"
    fallback = "execute_query" if write else "execute_command"
    runner = getattr(adapter, preferred, None) or getattr(adapter, fallback, None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params or {})
    if hasattr(result, "__await__"):
        result = await result
    return result


def _rows(result: Any) -> List[Any]:
    """Normalise a driver result into a list of rows (tolerant of shapes)."""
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


#: Column order of :data:`_SELECT_RUN_SQL` - the single place that knows how a
#: positional driver row (psycopg ``Row``, sqlite tuple, test double) is read.
_RUN_ROW_COLUMNS = (
    "id",
    "project_id",
    "binding_id",
    "kind",
    "status",
    "image",
    "argv",
    "exit_code",
    "summary",
    "error",
    "created_at",
    "started_at",
    "finished_at",
    "cm_type",
    "enabled",
    "inventory",
    "config",
    "secret_ref",
    # F1.5 repository coordinates (migration 024). Appended LAST so a driver
    # row from a pre-024 database - or a test double that predates them - maps
    # onto the columns above unchanged and simply reports these as absent.
    "repo_url",
    "repo_branch",
    "repo_subdir",
    "inventory_mode",
    # Kanban 4.2 targeted remediation (migration 058). Appended LAST for the
    # same ordinal-honesty reason: a driver row (or test double) from before
    # these columns simply reports them as absent (row_to_dict yields None).
    "target_host",
    "source_event_id",
)


def row_to_dict(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    """Map ONE driver row onto ``columns`` whatever shape the driver returned.

    Covers the four shapes this codebase meets in the wild: mapping rows,
    SQLAlchemy ``Row`` (integer-indexable AND ``_mapping``-aware), positional
    tuples from cursors/test doubles, and attribute-style ORM rows. Missing
    columns yield ``None`` rather than an IndexError - a shorter row is a
    degraded read, not a crash.
    """
    if row is None:
        return {column: None for column in columns}
    if isinstance(row, dict):
        return {column: row.get(column) for column in columns}
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        try:
            return {column: mapping[column] for column in columns if column in mapping}
        except (TypeError, KeyError, IndexError):
            pass
    if isinstance(row, (list, tuple)):
        return {
            column: row[index] if index < len(row) else None
            for index, column in enumerate(columns)
        }
    return {column: getattr(row, column, None) for column in columns}


def _cells(row: Any) -> Dict[str, Any]:
    """Map a run+binding join row onto :data:`_RUN_ROW_COLUMNS`."""
    return row_to_dict(row, _RUN_ROW_COLUMNS)


#: Joined read: the run row PLUS the binding that produced it. One statement, so
#: a run can never be executed against a binding snapshot that disagrees with it.
_SELECT_RUN_SQL = (
    "SELECT r.id, r.project_id, r.binding_id, r.kind, r.status, r.image, r.argv, "
    "r.exit_code, r.summary, r.error, r.created_at, r.started_at, r.finished_at, "
    "b.cm_type, b.enabled, b.inventory, b.config, b.secret_ref, "
    "b.repo_url, b.repo_branch, b.repo_subdir, b.inventory_mode, "
    "r.target_host, r.source_event_id "
    "FROM cm_runs r JOIN cm_bindings b ON b.id = r.binding_id WHERE r.id = %(run_id)s"
)

_MARK_RUNNING_SQL = (
    "UPDATE cm_runs SET status = 'running', started_at = CURRENT_TIMESTAMP "
    "WHERE id = %(run_id)s"
)

#: Audit stamp written BEFORE execution: the image tag and the exact argv vector
#: this run will use. Written first so a crashed container is still attributable.
RECORD_RUN_PLAN_SQL = (
    "UPDATE cm_runs SET image = %(image)s, argv = %(argv)s::jsonb WHERE id = %(run_id)s"
)

#: Terminal-state write shared by the Celery executor and the router's inline
#: dry-run, so both leave IDENTICALLY shaped rows behind.
FINISH_RUN_SQL = (
    "UPDATE cm_runs SET status = %(status)s, exit_code = %(exit_code)s, "
    "log_tail = %(log_tail)s, summary = %(summary)s::jsonb, error = %(error)s, "
    "finished_at = CURRENT_TIMESTAMP WHERE id = %(run_id)s"
)



def truncate_log_tail(text: str, limit: int = LOG_TAIL_BYTES) -> str:
    """Bound the DURABLE log residue (the live stream already showed everything).

    Byte-accurate on purpose: ``cm_runs.log_tail`` is TEXT and the 64 KB promise
    is about storage, not character counts. Multibyte cuts decode with
    ``replace`` rather than raising.
    """
    encoded = (text or "").encode("utf-8", "replace")
    if len(encoded) <= limit:
        return text or ""
    return encoded[-limit:].decode("utf-8", "replace")


def _truncate_tail(text: str, limit: int = LOG_TAIL_BYTES) -> str:
    """Internal shorthand for :func:`truncate_log_tail`."""
    encoded = (text or "").encode("utf-8", "replace")
    if len(encoded) <= limit:
        return text or ""
    return encoded[-limit:].decode("utf-8", "replace")


def _resolve_secret(secret_ref: str) -> str:
    """Fetch a secret VALUE from OpenBao for ``secret_ref`` (a KV path).

    The plaintext is returned to the caller ONLY so it can be placed in the
    container environment; it is never logged, never persisted and never part of
    an argv vector. Any failure collapses to :class:`CmRuntimeError` whose
    message carries the PATH, which is public information by contrast.
    """
    binary = shutil.which("openbao") or shutil.which("vault")
    if binary is None:
        raise CmRuntimeError(
            "secret backend CLI (openbao/vault) not found on PATH - cannot resolve "
            f"secret_ref {secret_ref!r}"
        )
    try:
        completed = subprocess.run(  # noqa: S603 - argv list, no shell
            [binary, "kv", "get", "-field=value", secret_ref],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CmRuntimeError(
            f"secret_ref {secret_ref!r} could not be read ({type(exc).__name__})"
        ) from exc
    if completed.returncode != 0:
        raise CmRuntimeError(
            f"secret_ref {secret_ref!r} could not be read "
            f"(exit {completed.returncode})"
        )
    value = (completed.stdout or "").strip()
    if not value:
        raise CmRuntimeError(f"secret_ref {secret_ref!r} resolved to an empty value")
    return value


class _LogThrottle:
    """Batch log lines so a chatty converge cannot flood the Redis bus.

    Flushes when EITHER :data:`LOG_FLUSH_LINES` lines accumulated or
    :data:`LOG_FLUSH_SECONDS` elapsed - whichever comes first. Buffered lines are
    emitted INDIVIDUALLY at flush time so the wire shape stays the documented
    ``{"channel", "line"}`` one frame per line.
    """

    def __init__(self, on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None):
        self._on_event = on_event
        self._buffer: List[tuple] = []
        self._sent_at = time.monotonic()

    def line(self, channel: str, text: str) -> None:
        if self._on_event is None:
            return
        self._buffer.append((channel, text))
        now = time.monotonic()
        if len(self._buffer) >= LOG_FLUSH_LINES or (now - self._sent_at) >= LOG_FLUSH_SECONDS:
            self.flush(now)

    def flush(self, now: Optional[float] = None) -> None:
        if not self._buffer or self._on_event is None:
            self._buffer.clear()
            return
        buffered, self._buffer = self._buffer, []
        self._sent_at = now if now is not None else time.monotonic()
        for channel, text in buffered:
            try:
                self._on_event(EVENT_LOG, {"channel": channel, "line": text})
            except Exception as exc:  # noqa: BLE001 - observers never break a run
                logger.debug("cm event observer failed: %s", exc)


#: Errors that prove the PROBE ACTUALLY RAN. Only these justify a Layer-B
#: drift ledger row: a verify run rejected before its container started
#: (``binding_disabled``, ``cli_unavailable:*``, ``secret_unresolved``,
#: ``runtime_unavailable``) learned nothing about the managed fleet, and a
#: ledger row claiming an observation for it would be a fiction. Streaming
#: failures - a non-zero exit or a timeout - DID contact the nodes.
_STREAMED_FAILURE_PREFIXES = ("exit_",)
_STREAMED_FAILURE_EXACT = frozenset({"timeout"})


def _is_streamed_failure(error: Any) -> bool:
    """True when a failed run's ``error`` came from the streaming phase."""
    text = str(error or "")
    return text.startswith(_STREAMED_FAILURE_PREFIXES) or text in _STREAMED_FAILURE_EXACT


async def _normalize_verify_drift(
    adapter: Any,
    record: Mapping[str, Any],
    terminal_fields: Mapping[str, Any],
) -> None:
    """Feed a COMPLETED verify run to the Layer-B drift adapters (EVOLUTION-PLAN F2.7).

    Fire-and-forget BY CONTRACT: :func:`services.drift.cm_events.normalize_completed_verify_run`
    already swallows every fault internally, and this wrapper catches the rest so
    normalization can never sink a run whose verdict is already persisted. The
    import is LAZY (exactly like the drift imports in :mod:`celery_worker`): a
    converge-only deployment pays nothing for the CM parsers it never invokes.

    Only ``kind == 'verify'`` qualifies. Converge mutates, dry-run and preview
    simulate a DIFFERENT thing, and none of them produce the check-mode output
    the adapters read.
    """
    from services.drift.cm_events import normalize_completed_verify_run  # lazy import

    merged = {**dict(record or {}), **dict(terminal_fields or {})}
    await normalize_completed_verify_run(db=adapter, run_row=merged)


async def execute_cm_run(
    run_id: str,
    *,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Drive one persisted run end to end (COROUTINE - Celery and the API
    both reach it through ``asyncio.run`` / ``await``).

    Flow: load the run with its binding -> mark ``running`` -> resolve image,
    render the workspace and build the argv (both recorded on the row for
    audit) -> optionally resolve ``secret_ref`` into ``CM_SECRET`` -> stream the
    container -> persist the terminal state.

    Ghost run ids (deleted row, wrong shard, replayed message) return
    ``{'status': 'skipped'}`` instead of raising: a Celery retry storm over a row
    that no longer exists helps nobody.
    """
    rid = str(run_id or "").strip()
    if not rid:
        return {"run_id": run_id, "status": "skipped", "reason": "run_id_required"}

    adapter = _adapter()
    if adapter is None:
        logger.warning("cm run %s skipped: no database adapter", rid)
        return {"run_id": rid, "status": "skipped", "reason": "no_database_adapter"}

    rows = _rows(await _execute(adapter, _SELECT_RUN_SQL, {"run_id": rid}))
    if not rows:
        # Ghost: nothing to execute, nothing to blame.
        logger.info("cm run %s not found - skipping", rid)
        return {"run_id": rid, "status": "skipped", "reason": "run_not_found"}
    record = _cells(rows[0])

    kind = str(record.get("kind") or "converge").strip().lower()
    cm_type = str(record.get("cm_type") or "").strip().lower()
    channels = {"stdout": 0, "stderr": 0}
    throttle = _LogThrottle(on_event)

    async def _fail(error: str, exit_code: Optional[int] = None, started: float = 0.0) -> Dict[str, Any]:
        summary = {
            "duration_ms": int((time.monotonic() - started) * 1000) if started else 0,
            "timed_out": False,
            "channels": dict(channels),
        }
        throttle.flush()
        await _execute(
            adapter,
            FINISH_RUN_SQL,
            {
                "run_id": rid,
                "status": STATUS_FAILED,
                "exit_code": exit_code,
                "log_tail": "",
                "summary": json.dumps(summary),
                "error": error[:512],
            },
            write=True,
        )
        if on_event is not None:
            try:
                on_event(EVENT_FAILED, {"run_id": rid, "exit_code": exit_code, "error": error})
            except Exception as exc:  # noqa: BLE001
                logger.debug("cm failure event dropped for %s: %s", rid, exc)
        if kind == "verify" and _is_streamed_failure(error):
            # The container STARTED and talked to the fleet before dying, so the
            # observation is real even though the verdict is not: F2.7 ledges it
            # (classification ``failed``) and writes no events from it.
            try:
                await _normalize_verify_drift(
                    adapter,
                    record,
                    {
                        "status": STATUS_FAILED,
                        "exit_code": exit_code,
                        "log_tail": "",
                        "finished_at": datetime.now(timezone.utc),
                    },
                )
            except Exception as exc:  # noqa: BLE001 - normalization must never sink a run
                logger.warning("cm drift normalization failed for run %s: %s", rid, exc)
        return {"run_id": rid, "status": STATUS_FAILED, "exit_code": exit_code, "error": error}

    if not record.get("enabled", True):
        return await _fail("binding_disabled")

    started = time.monotonic()
    await _execute(adapter, _MARK_RUNNING_SQL, {"run_id": rid}, write=True)

    binding = {
        "id": record.get("binding_id"),
        "cm_type": cm_type,
        "inventory": record.get("inventory") or {},
        "config": record.get("config") or {},
        # F1.5: the executor honours the SAME repository binding the API does.
        # Absent on a pre-024 row (and on every test double that predates the
        # columns), which simply means "no repository" - the previous behaviour.
        "repo_url": record.get("repo_url"),
        "repo_branch": record.get("repo_branch"),
        "repo_subdir": record.get("repo_subdir"),
        "inventory_mode": record.get("inventory_mode") or DEFAULT_INVENTORY_MODE,
    }

    # Targeted remediation (kanban 4.2): a run carrying target_host converges ONLY
    # that host. An empty match FAILS LOUDLY - converging zero hosts while reporting
    # success would be the polite lie this lane refuses.
    target_host = str(record.get("target_host") or "").strip()
    if target_host:
        kept = filter_inventory_for_target(binding.get("inventory"), target_host)
        if not kept:
            logger.warning("cm run %s target host '%s' not in inventory", rid, target_host)
            return await _fail("target_host_not_found", started=started)
        binding["inventory"] = {"hosts": kept}

    try:
        image = resolve_image(cm_type)
        argv = build_argv(
            cm_type,
            kind,
            Path("."),
            override_argv=(record.get("config") or {}).get("argv"),
        )
        # Cheapest possible gate: the image cannot run this program, so do not
        # bother rendering a workspace nobody will consume.
        ensure_cli_available(cm_type, argv)
        workspace = prepare_workspace(str(record.get("project_id")), binding)
    except CmCliUnavailable as exc:
        # Must precede the CmRuntimeError clause below - this IS a
        # CmRuntimeError, and a coarser handler would flatten the diagnosis.
        logger.warning(
            "cm run %s cannot start: '%s' is not bundled in the %s runner image",
            rid,
            exc.program,
            exc.cm_type,
        )
        return await _fail(f"cli_unavailable:{exc.program}"[:512], started=started)
    except (CmArgvRejected, CmBindingRejected, ValueError) as exc:
        logger.warning("cm run %s rejected before execution: %s", rid, exc)
        return await _fail(f"argv_rejected:{exc}"[:512], started=started)
    except CmRuntimeError as exc:
        logger.error("cm run %s cannot start: %s", rid, exc)
        return await _fail("runtime_unavailable", started=started)

    await _execute(
        adapter,
        RECORD_RUN_PLAN_SQL,
        {"run_id": rid, "image": image, "argv": json.dumps(list(argv))},
        write=True,
    )

    env: Dict[str, str] = {}
    secret_ref = str(record.get("secret_ref") or "").strip()
    if secret_ref:
        try:
            # Value travels to the container via CM_SECRET only (bare -e form).
            env["CM_SECRET"] = await _thread_call(_resolve_secret, secret_ref)
            logger.info("cm run %s resolved secret_ref %s", rid, secret_ref)
        except CmRuntimeError as exc:
            logger.error("cm run %s secret resolution failed: %s", rid, exc)
            return await _fail("secret_unresolved", started=started)

    def _observe(channel: str, text: str) -> None:
        channels[channel if channel in channels else "stdout"] += 1
        throttle.line(channel, text)

    try:
        result = await _thread_call(
            run_stream,
            image,
            argv,
            workspace,
            env,
            timeout_for_kind(kind),
            _observe,
        )
    except CmCliUnavailable as exc:
        # Defence in depth: run_stream polices the same gap, but the row must
        # classify it precisely even if that guard is ever reordered.
        logger.error(
            "cm run %s refused: '%s' is absent from the pinned %s runner image",
            rid,
            exc.program,
            exc.cm_type,
        )
        return await _fail(f"cli_unavailable:{exc.program}"[:512], started=started)
    except CmRuntimeError as exc:
        logger.error("cm run %s runtime unavailable: %s", rid, exc)
        return await _fail("runtime_unavailable", started=started)
    except Exception as exc:  # noqa: BLE001 - a crashed run is a failed run
        logger.exception("cm run %s crashed", rid)
        return await _fail(f"execution_error:{type(exc).__name__}"[:512], started=started)

    throttle.flush()
    exit_code = result.get("exit_code")
    timed_out = bool(result.get("timed_out"))
    succeeded = exit_code == 0 and not timed_out
    duration_ms = int((time.monotonic() - started) * 1000)
    summary = {
        "duration_ms": duration_ms,
        "timed_out": timed_out,
        "channels": dict(channels),
    }
    error = None
    if timed_out:
        error = "timeout"
    elif exit_code != 0:
        error = f"exit_{exit_code}"

    await _execute(
        adapter,
        FINISH_RUN_SQL,
        {
            "run_id": rid,
            "status": STATUS_SUCCEEDED if succeeded else STATUS_FAILED,
            "exit_code": exit_code,
            "log_tail": _truncate_tail(str(result.get("output_tail") or "")),
            "summary": json.dumps(summary),
            "error": error,
        },
        write=True,
    )

    if on_event is not None:
        try:
            if succeeded:
                on_event(
                    EVENT_COMPLETE,
                    {"run_id": rid, "exit_code": exit_code, "duration_ms": duration_ms},
                )
            else:
                on_event(
                    EVENT_FAILED,
                    {"run_id": rid, "exit_code": exit_code, "error": error or "non_zero_exit"},
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("cm terminal event dropped for %s: %s", rid, exc)

    if kind == "verify":
        # F2.7: a verify run is the platform's chance to learn what the managed
        # fleet looks like. Normalization runs AFTER the completion event so the
        # caller hears "done" promptly instead of waiting on bookkeeping, and it
        # carries the SAME terminal fields that were just written.
        try:
            await _normalize_verify_drift(
                adapter,
                record,
                {
                    "status": STATUS_SUCCEEDED if succeeded else STATUS_FAILED,
                    "exit_code": exit_code,
                    "log_tail": _truncate_tail(str(result.get("output_tail") or "")),
                    "finished_at": datetime.now(timezone.utc),
                },
            )
        except Exception as exc:  # noqa: BLE001 - normalization must never sink a run
            logger.warning("cm drift normalization failed for run %s: %s", rid, exc)

    logger.info(
        "cm run %s finished: status=%s exit_code=%s duration_ms=%s",
        rid,
        STATUS_SUCCEEDED if succeeded else STATUS_FAILED,
        exit_code,
        duration_ms,
    )
    return {
        "run_id": rid,
        "status": STATUS_SUCCEEDED if succeeded else STATUS_FAILED,
        "exit_code": exit_code,
    }


async def _thread_call(func: Callable[..., Any], *args: Any) -> Any:
    """Blocking helper on a worker thread, so the event loop stays responsive."""
    import asyncio

    return await asyncio.to_thread(func, *args)


def new_run_id() -> str:
    """Application-generated run id (VARCHAR primary keys, no DB sequences)."""
    return uuid.uuid4().hex
