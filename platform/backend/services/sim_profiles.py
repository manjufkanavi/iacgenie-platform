# SPDX-License-Identifier: MPL-2.0
"""VFY-3.2: simulation profiles + deterministic provider-overrides transformer for honest
simulated apply against Floci. Unsupported resources are reported as skipped, never faked.

No real-cloud credentials live here — the only credential literals are the well-known
Floci/LocalStack dummy pair ``test``/``test``.

Why this module exists (contract: docs/TOFU_VERIFY_LOOP_PLAN.md §6):
    Floci speaks real AWS wire protocol but only emulates a handful of services
    (S3, DynamoDB, SQS, SNS, SSM, SecretsManager). An EKS-class stack therefore CANNOT be
    applied faithfully against it. Instead of pretending, this module offers three
    deterministic *simulation profiles*:

      * ``floci-native`` — curated template stacks that are already Floci-ready;
      * ``transform``    — rewrites ``provider "aws"`` blocks into
        :data:`PROVIDER_OVERRIDES_FILENAME` (endpoints -> Floci, skip-validation flags,
        dummy creds), comments out every unsupported resource block and publishes an
        honest :data:`SIM_REPORT_FILENAME` describing what was kept vs skipped;
      * ``plan-only``    — full fidelity ``tofu plan``, never apply.

    Design rules honoured throughout:
      * PURELY DETERMINISTIC — no LLM, no randomness, no network. Same input directory
        in, byte-identical artefacts out (modulo the ``created_at_utc`` stamp).
      * FAIL CLOSED — :func:`apply_guard` is the single choke point shared by the REST
        apply path (``routers/tofu.py``) and the orchestrator's ``applying`` node;
        anything unexpected refuses the apply.
      * HONEST — a resource Floci cannot emulate is commented out AND listed in the
        report with a reason. Nothing is silently invented or reported as created.
      * IMPORT-LIGHT — only the standard library; the database is touched lazily inside
        :func:`resolve_policy` so unit tests never need one.

Public surface (used by routers/tofu.py, modules/workflow_engine/orchestrator.py and the
VFY-3.2 tests): :data:`PROFILES`, :func:`get_profile`, :func:`sim_enabled`,
:func:`default_endpoint`, :func:`resolve_policy`, :func:`analyze_stack`,
:func:`decide_profile`, :func:`apply_guard`, :func:`transform_stack`,
:func:`load_sim_report`, :data:`TEMPLATES`, :func:`materialize_template`.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Environment / constants
# ---------------------------------------------------------------------------

#: Master switch for simulated apply (compose wires this per environment).
SIM_ENABLED_ENV = "IACGENIE_SIM_ENABLED"
#: Base URL of the Floci (LocalStack OSS compatible) emulator.
FLOCI_ENDPOINT_ENV = "FLOCI_ENDPOINT"
#: Compose-default emulator address; overridden by :data:`FLOCI_ENDPOINT_ENV`.
DEFAULT_FLOCI_ENDPOINT = "http://iacgenie-floci:4566"

#: Honest skip report written into the session workspace by the transformer.
SIM_REPORT_FILENAME = "sim_report.json"
#: Generated provider configuration carrying the Floci endpoint overrides.
PROVIDER_OVERRIDES_FILENAME = "provider_overrides.tf"

#: A resource type is SUPPORTED iff it starts with one of these prefixes.
SUPPORTED_SERVICE_PREFIXES = (
    "aws_s3_",
    "aws_dynamodb_",
    "aws_sqs_",
    "aws_sns_",
    "aws_ssm_",
    "aws_secretsmanager_",
)

#: Human-readable explanation attached to every skipped resource.
SKIP_REASON = "not emulated by Floci (sim coverage: s3, dynamodb, sqs, sns, ssm, secretsmanager)"

#: Prefix of every line this module generates or comments into a stack.
MARKER = "[iacgenie-sim]"

#: Truthy spellings accepted for :data:`SIM_ENABLED_ENV`.
_TRUTHY = frozenset({"1", "true", "yes", "on"})

#: Region used when a stack declares none.
DEFAULT_REGION = "us-east-1"


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class ProfileSpec:
    """One simulation profile: what it permits and how it prepares a stack."""

    id: str
    description: str
    allow_apply: bool
    transform: bool
    template_pack: Optional[str] = None


@dataclass
class SimPolicy:
    """Resolved simulation posture for one session (DB intent + environment reality)."""

    sim_target: str = "none"
    sim_profile_id: Optional[str] = None
    sim_enabled: bool = False
    floci_endpoint: str = DEFAULT_FLOCI_ENDPOINT


@dataclass
class ResourceRef:
    """A single ``resource "TYPE" "NAME"`` block located in a stack file."""

    type: str
    name: str
    file: str


@dataclass
class StackAnalysis:
    """Deterministic classification of a workspace's ``*.tf`` inventory."""

    kept: List[ResourceRef] = field(default_factory=list)
    skipped: List[ResourceRef] = field(default_factory=list)
    provider_blocks: int = 0
    regions_seen: List[str] = field(default_factory=list)

    @property
    def unsupported_present(self) -> bool:
        """True when at least one resource is outside Floci's emulation coverage."""
        return bool(self.skipped)

    @property
    def supported_present(self) -> bool:
        """True when at least one resource can really be applied against Floci."""
        return bool(self.kept)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

PROFILES: Dict[str, ProfileSpec] = {
    "floci-native": ProfileSpec(
        "floci-native",
        "curated Floci-ready template stacks; apply allowed as-is",
        True,
        False,
        template_pack="s3-dynamodb-sqs",
    ),
    "transform": ProfileSpec(
        "transform",
        "deterministic provider-overrides transformer; unsupported resources "
        "commented out + reported",
        True,
        True,
    ),
    "plan-only": ProfileSpec(
        "plan-only",
        "full-fidelity plan, never apply; honest default for unsupported-resource stacks",
        False,
        False,
    ),
}


def get_profile(profile_id: Optional[str]) -> Optional[ProfileSpec]:
    """Look a profile up by id; ``None`` for unknown/absent ids."""
    if not profile_id:
        return None
    return PROFILES.get(str(profile_id))


# ---------------------------------------------------------------------------
# Environment readers
# ---------------------------------------------------------------------------


def sim_enabled() -> bool:
    """True only for explicit truthy spellings of :data:`SIM_ENABLED_ENV`."""
    raw = os.environ.get(SIM_ENABLED_ENV, "")
    return str(raw or "").strip().lower() in _TRUTHY


def default_endpoint() -> str:
    """Configured Floci endpoint (trailing slash stripped) or the compose default."""
    raw = str(os.environ.get(FLOCI_ENDPOINT_ENV) or "").strip()
    return (raw or DEFAULT_FLOCI_ENDPOINT).rstrip("/")


def _utc_now_iso() -> str:
    """Second-resolution UTC timestamp in ISO-8601/Zulu form (stable, sortable)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


async def resolve_policy(session_id: str) -> SimPolicy:
    """Resolve the simulation policy for ``session_id`` — best effort, FAIL CLOSED.

    The database contributes ONLY the operator intent (``sim_target`` +
    ``sim_profile_id``); the enable flag and the endpoint always come from the
    environment. Any DB problem, missing row or surprise shape collapses to the
    safest possible policy (target ``none`` ⇒ apply refused downstream).

    ``db_provider`` is imported INSIDE the function so unit tests can exercise this
    without a database (flat-import layout: ``db.db_provider`` is patched wholesale).

    VFY-3.2 also taught ``PostgreSQLAdapter.get_generation_job`` to project
    ``sim_target`` / ``sim_profile_id`` (the columns physically landed in migration
    009), so the DB intent arrives intact. The reader still tolerates both row
    shapes defensively, and ``update_generation_job`` accepts both keys, so the
    write path is operator-ready.
    """
    policy = SimPolicy()
    try:
        from db.db_provider import db_provider

        job = await db_provider.adapter.get_generation_job(session_id)
        if isinstance(job, dict):
            policy.sim_target = str(job.get("sim_target") or "none")
            policy.sim_profile_id = job.get("sim_profile_id") or None
    except Exception as e:  # noqa: BLE001 - fail closed, never propagate
        logger.warning(
            "sim policy lookup failed for session %s (falling back to defaults): %s",
            session_id,
            e,
        )
        policy = SimPolicy()
    # Environment overlays win regardless of what the database said.
    policy.sim_enabled = sim_enabled()
    policy.floci_endpoint = default_endpoint()
    logger.info(
        "resolved sim policy session=%s target=%s profile=%s enabled=%s endpoint=%s",
        session_id,
        policy.sim_target,
        policy.sim_profile_id,
        policy.sim_enabled,
        policy.floci_endpoint,
    )
    return policy


# ---------------------------------------------------------------------------
# Minimal HCL block scanner (good enough for machine-written stacks)
# ---------------------------------------------------------------------------

#: ``resource "TYPE" "NAME"`` / ``provider "PROVIDER" ["ALIAS"]`` header prefix.
#: Deliberately does NOT consume the opening brace: whatever follows the labels is
#: inspected separately (brace on this line, brace on the next line, or a trailing
#: ``#``/``//`` comment), so the brace consumer always starts exactly at the ``{``.
_BLOCK_HEADER_RE = re.compile(r'^(resource|provider)\s+"([^"]+)"(?:\s+"([^"]+)")?\s*')
#: ``region = "us-east-1"`` style assignments (scanned on comment-free text only).
_REGION_RE = re.compile(r"\bregion\s*=\s*\"([^\"]+)\"")
#: Character used to blank out string interiors while counting braces.
_MASK_CHAR = "~"


def _mask_and_strip(line: str, state: Dict[str, bool]) -> Tuple[str, str]:
    """Return ``(masked, clean)`` renderings of one physical line.

    ``masked`` blanks comments and replaces every character INSIDE a double-quoted
    string with :data:`_MASK_CHAR`, so brace counting can never be confused by a
    ``{`` living in a string, a comment or a ``/* ... */`` span. ``clean`` removes
    comments but keeps strings intact and is therefore used for header detection.
    ``\\"`` escapes inside strings are honoured. Heredocs (``<<EOT``) are deliberately
    out of scope: generated stacks are simple and machine-written.
    """
    masked: List[str] = []
    clean: List[str] = []
    in_string = state.get("in_string", False)
    in_block_comment = state.get("in_block_comment", False)
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                masked.append("  ")
                clean.append("  ")
                i += 2
                continue
            masked.append(" ")
            clean.append(" ")
            i += 1
            continue
        if in_string:
            if ch == "\\" and nxt:
                # Escaped character (typically \\\"): neither terminates the string
                # nor contributes a structural character — even when it LOOKS like a
                # brace, so the masked rendering stays brace-free and length-preserving.
                masked.append(ch)
                clean.append(ch)
                masked.append(_MASK_CHAR)
                clean.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_string = False
                masked.append('"')
                clean.append('"')
                i += 1
                continue
            masked.append(_MASK_CHAR)
            clean.append(ch)
            i += 1
            continue
        if ch == '"':
            in_string = True
            masked.append('"')
            clean.append('"')
            i += 1
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            masked.append("  ")
            clean.append("  ")
            i += 2
            continue
        if ch == "#" or (ch == "/" and nxt == "/"):
            pad = " " * (n - i)
            masked.append(pad)
            clean.append(pad)
            break
        masked.append(ch)
        clean.append(ch)
        i += 1
    state["in_string"] = in_string
    state["in_block_comment"] = in_block_comment
    return "".join(masked), "".join(clean)


def _split_lines(text: str) -> Tuple[List[str], List[str], List[str]]:
    """Split ``text`` into ``(raw, masked, clean)`` line triples sharing one state."""
    raw_lines = text.splitlines()
    state: Dict[str, bool] = {"in_string": False, "in_block_comment": False}
    masked_lines: List[str] = []
    clean_lines: List[str] = []
    for raw in raw_lines:
        masked, clean = _mask_and_strip(raw, state)
        masked_lines.append(masked)
        clean_lines.append(clean)
    return raw_lines, masked_lines, clean_lines


def _scan_hcl_blocks(text: str) -> List[Dict[str, Any]]:
    """Find every ``resource`` / ``provider`` block in ``text`` (line oriented).

    Returns one dict per block::

        {"kind": "resource"|"provider",
         "subtype": <second label, e.g. a provider alias, or None>,
         "type": <first label>, "name": <second label or "">,
         "start_line": int, "end_line": int, "lines": [...]}

    Line indexes are 0-based and INCLUSIVE. Robustness (per VFY-3.2 scope: perfect HCL
    parsing is not required, generated stacks are machine-written and simple):
    labels on one line, the opening brace on the same OR the next line, arbitrarily
    nested inner blocks, ``#`` / ``//`` line comments and ``/* */`` spans, and
    double-quoted strings (with ``\\"`` escapes) that contain braces.
    """
    raw_lines, masked_lines, clean_lines = _split_lines(text)
    blocks: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    depth = 0
    col = 0
    idx = 0
    total = len(raw_lines)

    while idx < total:
        if current is None:
            header = _BLOCK_HEADER_RE.match(clean_lines[idx]) if depth == 0 else None
            if header is None:
                idx += 1
                col = 0
                continue
            current = {
                "kind": header.group(1),
                "type": header.group(2),
                "subtype": header.group(3),
                "name": header.group(3) or "",
                "start_line": idx,
                "end_line": idx,
                "lines": [],
            }
            remainder = clean_lines[idx][header.end() :]
            if remainder.startswith("{"):
                # Opening brace shares the header line: resume exactly at that brace.
                col = header.end()
            else:
                # Brace lives on a FOLLOWING line (or this line only carries a
                # comment); start consuming from the next line instead.
                idx += 1
                col = 0
                continue
        # Consume structural braces from the current column onwards.
        closed = False
        for pos, ch in enumerate(masked_lines[idx][col:], start=col):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth <= 0:
                    depth = 0
                    current["end_line"] = idx
                    current["lines"] = raw_lines[current["start_line"] : idx + 1]
                    blocks.append(current)
                    current = None
                    closed = True
                    break
        if closed:
            idx += 1
            col = 0
            continue
        idx += 1
        col = 0
    return blocks


def _strip_comments(text: str) -> str:
    """Return ``text`` with comments blanked (strings preserved) — used for regions."""
    _, _, clean_lines = _split_lines(text)
    return "\n".join(clean_lines)


def _supports(type_: str) -> bool:
    """Prefix-membership test defining Floci emulation coverage."""
    return str(type_ or "").startswith(SUPPORTED_SERVICE_PREFIXES)


def _is_generated(name: str) -> bool:
    """True for artefacts THIS module owns (never re-analysed / re-written).

    Skipping our own ``provider_overrides.tf`` keeps repeated transforms convergent:
    the generated provider block is overwritten wholesale in step (d) instead of being
    discovered, commented out and counted again on the next pass.
    """
    return name == PROVIDER_OVERRIDES_FILENAME


def _iter_tf_files(workspace_dir: Path) -> List[Path]:
    """Sorted ``*.tf`` inventory: workspace root plus ONE level of sub-directories.

    Anything beneath a ``.terraform`` directory is ignored (vendored providers), as are
    this module's own generated files. Undecodable/unreadable files are tolerated by the
    callers, never fatal.
    """
    root = Path(workspace_dir)
    if not root.is_dir():
        return []
    candidates: List[Path] = []
    try:
        candidates.extend(sorted(root.glob("*.tf")))
        for child in sorted(p for p in root.iterdir() if p.is_dir()):
            candidates.extend(sorted(child.glob("*.tf")))
    except OSError as e:
        logger.warning("sim: cannot list %s: %s", root, e)
        return []
    selected: List[Path] = []
    seen: Set[str] = set()
    for path in candidates:
        if _is_generated(path.name):
            continue
        if any(part == ".terraform" for part in path.parts):
            continue
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        selected.append(path)
    return selected


def _rel_label(workspace_dir: Path, path: Path) -> str:
    """POSIX relative path used as the ``file`` field inside reports/markers."""
    try:
        return path.relative_to(Path(workspace_dir)).as_posix()
    except ValueError:  # pragma: no cover - defensive, paths always originate here
        return path.name


# ---------------------------------------------------------------------------
# Analysis / decisions
# ---------------------------------------------------------------------------


def analyze_stack(workspace_dir: str) -> StackAnalysis:
    """Classify every resource block of a workspace as kept (Floci-supported) or skipped."""
    root = Path(workspace_dir)
    analysis = StackAnalysis()
    regions: Set[str] = set()
    for path in _iter_tf_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            logger.warning("sim: unreadable stack file %s: %s", path, e)
            continue
        rel = _rel_label(root, path)
        for block in _scan_hcl_blocks(text):
            if block["kind"] == "provider":
                # Only UNNAMED ``provider "aws"`` blocks are superseded by the
                # generated overrides; aliased providers belong to the stack author.
                if block["subtype"] is None and block["type"] == "aws":
                    analysis.provider_blocks += 1
                continue
            ref = ResourceRef(type=block["type"], name=block["name"], file=rel)
            if _supports(block["type"]):
                analysis.kept.append(ref)
            else:
                analysis.skipped.append(ref)
        for match in _REGION_RE.finditer(_strip_comments(text)):
            value = (match.group(1) or "").strip()
            if value:
                regions.add(value)
    analysis.kept.sort(key=lambda r: (r.file, r.type, r.name))
    analysis.skipped.sort(key=lambda r: (r.file, r.type, r.name))
    analysis.regions_seen = sorted(regions)
    logger.debug(
        "sim: analyzed %s -> kept=%d skipped=%d providers=%d regions=%s",
        root,
        len(analysis.kept),
        len(analysis.skipped),
        analysis.provider_blocks,
        analysis.regions_seen,
    )
    return analysis


def decide_profile(policy: SimPolicy, analysis: Optional[StackAnalysis]) -> ProfileSpec:
    """Pick the profile deterministically: explicit id ▸ auto-downgrade ▸ transform."""
    explicit = get_profile(policy.sim_profile_id)
    if explicit is not None:
        return explicit
    if analysis is not None and analysis.skipped and not analysis.kept:
        # Stack has ONLY resources Floci cannot emulate: an apply would be theatre.
        return PROFILES["plan-only"]
    return PROFILES["transform"]


def apply_guard(policy: SimPolicy, profile: Optional[ProfileSpec]) -> Optional[str]:
    """Single choke point for simulated apply. ``None`` ⇒ allowed, else refusal reason.

    Check order is deliberate and fixed: profile integrity, then the master switch,
    then the target, then what the profile itself permits. Shared verbatim by the
    REST apply path and the orchestrator's ``applying`` node.
    """
    pid = profile.id if profile is not None else ""
    if profile is None or pid not in PROFILES:
        return f"unknown simulation profile '{pid}'"
    if not policy.sim_enabled:
        return f"simulated apply disabled: set {SIM_ENABLED_ENV}=true"
    if policy.sim_target != "floci":
        return f"apply refused: sim_target='{policy.sim_target}' (requires 'floci')"
    if not profile.allow_apply:
        return f"profile '{profile.id}' permits plan but not apply"
    return None


# ---------------------------------------------------------------------------
# Transformer
# ---------------------------------------------------------------------------

_SKIP_MARKER_TEMPLATE = (
    f"# {MARKER} SKIPPED (not emulated by Floci): {{rtype}}.{{rname}} — "
    f"see {SIM_REPORT_FILENAME}"
)
_PROVIDER_MARKER_LINE = (
    f"# {MARKER} provider block superseded by {PROVIDER_OVERRIDES_FILENAME}"
)

#: Byte-for-byte generated provider configuration (``{ep}`` / ``{region}`` substituted).
_PROVIDER_OVERRIDES_TEMPLATE = f'''# {MARKER} Generated by VFY-3.2 transformer — deterministic, do not hand-edit.
# Simulated apply target: Floci ({{ep}}). Credentials are the well-known Floci dummy pair.
provider "aws" {{
  region                      = "{{region}}"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
  s3_use_path_style           = true

  endpoints {{
    dynamodb       = "{{ep}}"
    s3             = "{{ep}}"
    secretsmanager = "{{ep}}"
    sns            = "{{ep}}"
    sqs            = "{{ep}}"
    ssm            = "{{ep}}"
    ec2            = "{{ep}}"
    iam            = "{{ep}}"
    sts            = "{{ep}}"
    logs           = "{{ep}}"
    cloudwatch     = "{{ep}}"
  }}
}}
'''

#: Previous-region hint so a second transform of an already-transformed workspace
#: reproduces the very same ``provider_overrides.tf`` (the original provider block is
#: commented out by then, so the region would otherwise disappear from active code).
_OVERRIDE_REGION_RE = re.compile(r'^\s*region\s*=\s*"([^"]+)"', re.MULTILINE)


def _previous_override_region(workspace_dir: Path) -> Optional[str]:
    """Region recorded by a previously generated overrides file, if any."""
    path = Path(workspace_dir) / PROVIDER_OVERRIDES_FILENAME
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.lstrip().startswith(f"# {MARKER}"):
        return None
    match = _OVERRIDE_REGION_RE.search(text)
    return (match.group(1) or "").strip() if match else None


def _block_marker(block: Dict[str, Any]) -> str:
    """Marker line inserted directly above a commented-out block."""
    if block["kind"] == "provider":
        return _PROVIDER_MARKER_LINE
    return _SKIP_MARKER_TEMPLATE.format(rtype=block["type"], rname=block["name"])


def _needs_rewrite(block: Dict[str, Any]) -> bool:
    """Unsupported resource, or an unnamed ``provider "aws"`` block (aliases spared)."""
    if block["kind"] == "resource":
        return not _supports(block["type"])
    return block["type"] == "aws" and block["subtype"] is None


def _comment_out(lines: List[str], start: int, end: int, marker: str) -> None:
    """Replace ``lines[start:end + 1]`` in place with a marker + ``'# '``-prefixed body."""
    extent = lines[start : end + 1]
    lines[start : end + 1] = [marker] + [f"# {ln}" for ln in extent]


#: Top-level HCL block headers for the dangling-reference pruning pass.
_PRUNE_HDR_RE = None  # lazily compiled (stdlib-only module policy)


def _prune_dangling_references(root: Path, skipped_addrs: Set[str]) -> int:
    """Comment out every REMAINING block that references a skipped address.

    ``transform_stack`` comments out unsupported resource blocks, but outputs,
    subscriptions, locals and other kept blocks may still reference them —
    ``tofu validate`` then fails with 'Reference to undeclared resource'. This
    pass iterates until stable: any active (uncommented) top-level block whose
    body mentions a pruned address gets commented out too. When a ``locals``
    block is pruned, the local names it defined join the prune set so blocks
    consuming ``local.<name>`` are pruned in the next pass.
    """
    global _PRUNE_HDR_RE
    import re as _re

    if _PRUNE_HDR_RE is None:
        _PRUNE_HDR_RE = _re.compile(
            r"(?m)^(resource|data|output|locals|variable|provider|module|terraform)"
            r'\s*(?:"[^"]*"\s*)*\{'
        )

    pruned = 0
    addrs = set(skipped_addrs)
    for _ in range(6):  # bounded fixpoint iterations
        changed = False
        for path in _iter_tf_files(root):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = text.splitlines()
            # Locate top-level blocks with depth-aware brace matching.
            blocks: List[tuple] = []
            pos = 0
            while True:
                m = _PRUNE_HDR_RE.search(text, pos)
                if not m:
                    break
                i = text.find("{", m.start())
                depth = 0
                j = i
                n = len(text)
                while j < n:
                    ch = text[j]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                # Quoted labels in the header (resource/data: type+name).
                import re as _re2

                label_parts = _re2.findall(r'"([^"]*)"', m.group(0))
                blocks.append(
                    (
                        m.group(1),
                        label_parts,
                        text.count("\n", 0, m.start()),
                        text.count("\n", 0, min(j, n - 1)),
                    )
                )
                pos = j + 1
            # Bottom-up splicing keeps earlier line indices valid.
            for kind, label_parts, s, e in sorted(blocks, key=lambda b: b[2], reverse=True):
                body = "\n".join(lines[s : e + 1])
                if body.lstrip().startswith("#"):
                    continue  # already commented out
                hit = None
                for addr in addrs:
                    if _re.search(r"\b" + _re.escape(addr) + r"\b", body):
                        hit = addr
                        break
                if hit is None:
                    continue
                if kind == "locals":
                    for lm in _re.finditer(r"(?m)^\s+([A-Za-z_][A-Za-z0-9_]*)\s*=", body):
                        addrs.add(f"local.{lm.group(1)}")
                # Register the pruned block's OWN address so its consumers get
                # pruned in a later pass (cascade). Data sources are referenced
                # as `data.<type>.<name>`; resources as bare `<type>.<name>`.
                if kind in ("resource", "data") and label_parts:
                    if kind == "data" and len(label_parts) >= 2:
                        addrs.add(f"data.{label_parts[0]}.{label_parts[1]}")
                    if kind == "resource" and len(label_parts) >= 2:
                        addrs.add(f"{label_parts[0]}.{label_parts[1]}")
                _comment_out(lines, s, e, f"# SIM PRUNED: referenced unavailable resource ({hit})")
                changed = True
                pruned += 1
            if changed:
                rendered = "\n".join(lines)
                if text.endswith("\n"):
                    rendered += "\n"
                try:
                    path.write_text(rendered, encoding="utf-8")
                except OSError:
                    pass
        if not changed:
            break
    return pruned


def transform_stack(workspace_dir: str, endpoint: Optional[str] = None) -> Dict[str, Any]:
    """Rewrite a workspace for honest simulated apply; return the skip report.

    Deterministic and (effectively) idempotent: running it repeatedly produces
    byte-identical :data:`PROVIDER_OVERRIDES_FILENAME` and ``main.tf`` content, and a
    byte-identical report modulo ``created_at_utc``. ``provider_blocks_rewritten``
    intentionally counts only blocks edited BY THIS PASS, so a no-op re-run reports 0.

    Steps: analyse ▸ comment out unsupported resources + unnamed ``provider "aws"``
    blocks (bottom-up splicing so line indices stay valid) ▸ write the generated
    provider overrides ▸ write :data:`SIM_REPORT_FILENAME`.
    """
    root = Path(workspace_dir)
    ep = (endpoint or default_endpoint()).rstrip("/")
    analysis = analyze_stack(root)

    regions = list(analysis.regions_seen)
    sticky = _previous_override_region(root)
    if sticky and sticky not in regions:
        regions.append(sticky)
    unique_regions = sorted(set(regions))
    region = unique_regions[0] if unique_regions else DEFAULT_REGION

    providers_rewritten = 0
    for path in _iter_tf_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            logger.warning("sim: unreadable stack file %s: %s", path, e)
            continue
        targets = [b for b in _scan_hcl_blocks(text) if _needs_rewrite(b)]
        if not targets:
            continue
        lines = text.splitlines()
        # Bottom-up so earlier extents keep their indices while later ones are spliced.
        for block in sorted(targets, key=lambda b: b["start_line"], reverse=True):
            _comment_out(
                lines,
                int(block["start_line"]),
                int(block["end_line"]),
                _block_marker(block),
            )
            if block["kind"] == "provider":
                providers_rewritten += 1
        rendered = "\n".join(lines)
        if text.endswith("\n"):
            rendered += "\n"
        try:
            path.write_text(rendered, encoding="utf-8")
        except OSError as e:
            logger.warning("sim: cannot rewrite %s: %s", path, e)

    overrides = (
        _PROVIDER_OVERRIDES_TEMPLATE.replace("{ep}", ep).replace("{region}", region)
    )

    # Prune dangling references: kept blocks (outputs, subscriptions, locals
    # consumers) that point at now-commented-out resources would fail
    # 'tofu validate' with "Reference to undeclared resource".
    skipped_addrs = {f"{r.type}.{r.name}" for r in analysis.skipped if r.name}
    pruned_refs = _prune_dangling_references(root, skipped_addrs)
    try:
        (root / PROVIDER_OVERRIDES_FILENAME).write_text(overrides, encoding="utf-8")
    except OSError as e:
        logger.warning("sim: cannot write %s: %s", PROVIDER_OVERRIDES_FILENAME, e)

    report: Dict[str, Any] = {
        "schema_version": 1,
        "generated_by": "vfy-3.2-transform",
        "endpoint": ep,
        "created_at_utc": _utc_now_iso(),
        "resources_total": len(analysis.kept) + len(analysis.skipped),
        "resources_kept": [
            {"type": r.type, "name": r.name, "file": r.file} for r in analysis.kept
        ],
        "resources_skipped": [
            {"type": r.type, "name": r.name, "file": r.file, "reason": SKIP_REASON}
            for r in analysis.skipped
        ],
        "provider_blocks_rewritten": providers_rewritten,
        "warnings": (
            [f"dangling_references_pruned: {pruned_refs}"] if pruned_refs else []
        ),
    }
    try:
        (root / SIM_REPORT_FILENAME).write_text(
            json.dumps(report, indent=2, sort_keys=False) + "\n", encoding="utf-8"
        )
    except OSError as e:
        logger.warning("sim: cannot write %s: %s", SIM_REPORT_FILENAME, e)
    logger.info(
        "sim: transformed %s -> kept=%d skipped=%d providers_rewritten=%d endpoint=%s",
        root,
        len(report["resources_kept"]),
        len(report["resources_skipped"]),
        providers_rewritten,
        ep,
    )
    return report


def load_sim_report(workspace_dir: str) -> Optional[Dict[str, Any]]:
    """Read back :data:`SIM_REPORT_FILENAME`; ``None`` when absent or unusable."""
    path = Path(workspace_dir) / SIM_REPORT_FILENAME
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("sim: unreadable %s: %s", SIM_REPORT_FILENAME, e)
        return None
    return loaded if isinstance(loaded, dict) else None


# ---------------------------------------------------------------------------
# Template packs (floci-native starter stacks)
# ---------------------------------------------------------------------------

#: Curated, Floci-ready starter stacks. ``{ep}`` is substituted at materialization.
TEMPLATES: Dict[str, str] = {
    "s3-dynamodb-sqs": '''terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region                      = "us-east-1"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
  s3_use_path_style           = true

  endpoints {
    dynamodb = "{ep}"
    s3       = "{ep}"
    sqs      = "{ep}"
  }
}

variable "name_prefix" {
  type    = string
  default = "iacgenie-demo"
}

resource "aws_s3_bucket" "demo" {
  bucket = "${var.name_prefix}-bucket"
}

resource "aws_dynamodb_table" "demo" {
  name         = "${var.name_prefix}-table"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"

  attribute {
    name = "id"
    type = "S"
  }
}

resource "aws_sqs_queue" "demo" {
  name = "${var.name_prefix}-queue"
}
''',
}


def materialize_template(pack_id: str, workspace_dir: str, endpoint: Optional[str] = None) -> bool:
    """Write ``main.tf`` for template pack ``pack_id``; ``False`` for unknown packs."""
    template = TEMPLATES.get(str(pack_id or ""))
    if template is None:
        logger.warning("sim: unknown template pack '%s'", pack_id)
        return False
    ep = (endpoint or default_endpoint()).rstrip("/")
    root = Path(workspace_dir)
    try:
        root.mkdir(parents=True, exist_ok=True)
        (root / "main.tf").write_text(template.replace("{ep}", ep), encoding="utf-8")
    except OSError as e:
        logger.warning("sim: cannot materialize pack '%s' into %s: %s", pack_id, root, e)
        return False
    logger.info("sim: materialized template pack '%s' into %s", pack_id, root)
    return True
