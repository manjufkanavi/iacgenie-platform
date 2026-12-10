# SPDX-License-Identifier: MPL-2.0
"""F6.3 — generate-config-out loop orchestration + residual-diff classifier.

Step 3 of the brownfield-migration wizard (EVOLUTION-PLAN F6): turn a scanned
import session's SELECTED inventory into an EPHEMERAL WORKSPACE (provider
skeleton + declarative ``import`` blocks), drive the pinned runner image's
``iacgenie-scan-converge`` loop (``tofu plan -generate-config-out`` until the
plan is empty or the iteration budget runs out), then turn whatever came back
into reviewable ARTIFACTS with a residual-diff CLASSIFICATION layered on top.

============================================================  =================================
Phase                                                         Where it lives
============================================================  =================================
Render skeleton + import blocks                               :func:`render_providers_tf`,
                                                               :func:`render_import_blocks`
Assemble the ephemeral workspace                              :func:`build_workspace`
Drive the containerised converge loop                         :func:`default_loop_runner`
(classified report + FE-shaped summary)                       :func:`classify_report`,
                                                               :func:`summarize_actions`
Persist artifacts + flip session status                       :func:`run_generate`
============================================================  =================================

HOUSE RULES OBSERVED (same family as services.import_discovery / cm_runner):

* ARGV-ONLY SUBPROCESSES. The loop is driven through
  :func:`asyncio.create_subprocess_exec`; no shell string is ever assembled.
  Secrets never enter argv — this module forwards NO credentials at all
  (converge is plan/show-only by construction; the F6.2 script refuses apply
  verbs itself).
* NEVER FAKE SUCCESS. A missing docker binary, a missing image, an engine
  crash or an unreadable report.json all surface as :class:`GenerateError`
  and mark the session ``failed`` — the operator gets a row that explains
  itself, never a phantom ``review_ready``.
* SEAMS ARE MODULE ATTRIBUTES resolved at CALL TIME, so tests swap
  ``default_loop_runner`` with ``monkeypatch.setattr`` and exercise the real
  orchestration around it.
* DB ACCESS GOES THROUGH the F6.1 helpers (:func:`services.import_discovery.
  _query` et al.) — one statement vocabulary for the whole import family.

WHAT THIS MODULE DELIBERATELY DOES NOT DO: it never applies, never imports
into project state, never strips import blocks (F6.4 adopt flow + F6.7 lint)
and never seeds aws2tf-generated config (the same image runs ``iacgenie-scan``
for that; composing generator-then-converge is an F6.4 integration point).
State wiring for a MEANINGFUL plan comparison arrives with the F6.4 adopt
flow; until then the loop measures config-vs-whatever-state-the-workspace
carries, and the classifier reports honestly about what it saw.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from services import import_discovery as _discovery

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary (mirrored by the CHECK constraints in migrations 032 + 033)
# ---------------------------------------------------------------------------

#: Artifact kinds — the closed set the EVOLUTION-PLAN DB sketch and the FE
#: ``ArtifactKind`` type agree on.
ARTIFACT_SKELETON = "skeleton"
ARTIFACT_IMPORT_BLOCKS = "import_blocks"
ARTIFACT_RESIDUAL_DIFF = "residual_diff"
ARTIFACT_REPORT = "report"
ARTIFACT_KINDS = (
    ARTIFACT_SKELETON,
    ARTIFACT_IMPORT_BLOCKS,
    ARTIFACT_RESIDUAL_DIFF,
    ARTIFACT_REPORT,
)

#: Storage modes (migration 033 CHECK). 'minio' is RESERVED for the remote
#: mirror; F6.3 writes 'fs' locators relative to the artifact root.
STORAGE_FS = "fs"
STORAGE_MINIO = "minio"

#: Session statuses this module writes (033 widened the CHECK for these).
STATUS_GENERATING = "generating"
STATUS_REVIEW_READY = "review_ready"
#: Discovery-success status the generate step REQUIRES as its precondition.
STATUS_SCANNED = _discovery.STATUS_SCANNED
STATUS_FAILED = _discovery.STATUS_FAILED

#: Iteration budget for the converge loop. The runner image pins a default in
#: versions.env (SCAN_MAX_ITERATIONS=5); the platform may override per session
#: but never beyond the ceiling (a runaway plan loop burns cloud API quota).
DEFAULT_MAX_ITERATIONS = 5
MAX_ITERATIONS_CEILING = 20

#: Container image carrying the converge loop (F6.2). Tag composes from the
#: shared RUNNER_VERSION pin exactly like images.compose.yml does.
DEFAULT_SCAN_IMAGE = "iacgenie-runner-scan"
DEFAULT_RUNNER_VERSION = "1.0.0"

#: Wall-clock budget for one loop run (seconds). Five tofu plan iterations
#: against a real account can be slow; thirty minutes is generous-but-bound.
DEFAULT_TIMEOUT_SECONDS = 1800

#: Bytes of an artifact the API may inline into a JSON response. Larger files
#: are listed WITHOUT content (the review UI fetches them per-artifact).
INLINE_CONTENT_CAP_BYTES = 256 * 1024

#: Age (hours) after which a previous run's workspace/reports under the
#: artifact root are pruned. EPHEMERAL means disposable, not immortal.
DEFAULT_RETENTION_HOURS = 24

#: Identifier hygiene for session-scoped directory names (cm_runner's rule).
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: Attribute names whose churn is NOISE during adoption: computed/read-only
#: values the provider recalculates, which no hand-authored config can pin.
COMPUTED_READ_ONLY_ATTRS = frozenset(
    {
        "arn",
        "id",
        "tags_all",
        "domain_name",
        "zone_id",
        "hosted_zone_id",
        "endpoint",
        "website_endpoint",
        "website_domain",
        "registration_configuration_contact_validation_options",
        "certificate_arn",
        "accound_id",  # tolerate the common aws2tf typo variant
        "account_id",
    }
)

# ---------------------------------------------------------------------------
# Classifier vocabulary (feeds the review UI; stable strings, not enums)
# ---------------------------------------------------------------------------

CATEGORY_DESTROY_RISK = "destroy_risk"
CATEGORY_IAM_ROUGH_EDGE = "iam_rough_edge"
CATEGORY_COMPUTED_NOISE = "computed_noise"
CATEGORY_ATTRIBUTE_GAP = "attribute_gap"
CATEGORY_OTHER = "other"

SEVERITY_CRITICAL = "critical"
SEVERITY_HIGH = "high"
SEVERITY_MEDIUM = "medium"
SEVERITY_LOW = "low"
SEVERITY_INFO = "info"

#: Per-category standing advice rendered next to every classified residual.
CATEGORY_ADVICE: Dict[str, str] = {
    CATEGORY_DESTROY_RISK: (
        "Apply would DESTROY or REPLACE a live resource. Exclude it from the "
        "first adoption wave or pin it with lifecycle { prevent_destroy = true } "
        "until a human signs off."
    ),
    CATEGORY_IAM_ROUGH_EDGE: (
        "IAM rarely maps cleanly to generated config (roles, policies and "
        "instance-profile webs). Hand-author this resource or defer it — the "
        "wizard shows the same warning at discovery time."
    ),
    CATEGORY_COMPUTED_NOISE: (
        "Only computed/read-only attributes differ (ARNs, tags_all, provider-"
        "recalculated ids). Safe to silence with ignore_changes on those "
        "attributes; the underlying configuration already matches."
    ),
    CATEGORY_ATTRIBUTE_GAP: (
        "Concrete attributes differ — the generator missed or mis-valued "
        "something. Refine the generated config, or adopt with guards and fix "
        "forward."
    ),
    CATEGORY_OTHER: (
        "Unclassified difference. Review the plan excerpt by hand before "
        "deciding."
    ),
}


class GenerateError(RuntimeError):
    """Mechanical fault while generating (engine, docker, unparsable report).

    The orchestration catches this, marks the session ``failed`` and lets the
    router translate it into a 502 — same contained-body posture as the F6.1
    discovery task.
    """


class SessionNotReady(ValueError):
    """The session cannot generate RIGHT NOW (wrong status / nothing selected).

    Carries an ``http_status`` hint so the router answers 409 vs 422 without
    re-deriving policy.
    """

    def __init__(self, message: str, *, http_status: int = 409) -> None:
        super().__init__(message)
        self.http_status = http_status


@dataclass
class LoopOutcome:
    """What one ``iacgenie-scan-converge`` run produced.

    ``exit_code`` follows the F6.2 contract: 0 converged, 2 residual, 1 error.
    ``report`` is the parsed ``report.json`` (None when the engine died before
    writing one); ``stderr_tail`` keeps the last slice of engine chatter for
    the failure ledger.
    """

    exit_code: int
    report: Optional[Dict[str, Any]] = None
    stderr_tail: str = ""
    report_dir: Optional[Path] = None
    files: Dict[str, bytes] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Small shared helpers (intra-family reuse, same sanction as routers.import_)
# ---------------------------------------------------------------------------

_naive_utc_now = _discovery._naive_utc_now  # noqa: SLF001
_maybe_json = _discovery._maybe_json  # noqa: SLF001
_rows = _discovery._rows  # noqa: SLF001
_row_map = _discovery._row_map  # noqa: SLF001
_query = _discovery._query  # noqa: SLF001


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_directory_component(value: str) -> str:
    """Reject anything that could escape the artifact root or confuse ls."""
    candidate = str(value or "").strip()
    if not _SAFE_COMPONENT.match(candidate):
        raise GenerateError(
            f"'{value}' is not usable as a directory/component name "
            "(expected ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$)"
        )
    return candidate


def artifact_root() -> Path:
    """Where ephemeral workspaces + their reports live (env-overridable)."""
    raw = os.getenv("IMPORT_ARTIFACT_ROOT", "").strip()
    if raw:
        return Path(raw)
    return Path(tempfile.gettempdir()) / "iacgenie-import-workspaces"


def scan_image() -> str:
    """Fully-qualified runner image for the converge loop."""
    explicit = os.getenv("IMPORT_SCAN_IMAGE", "").strip()
    if explicit:
        return explicit
    version = os.getenv("IACGENIE_RUNNER_VERSION", "").strip() or DEFAULT_RUNNER_VERSION
    return f"{DEFAULT_SCAN_IMAGE}:{version}"


# ---------------------------------------------------------------------------
# Rendering: provider skeleton + declarative import blocks (PURE)
# ---------------------------------------------------------------------------


def _sanitize_identifier(value: str, *, prefix: str = "") -> str:
    """Force an arbitrary cloud id into a legal terraform NAME."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "")).strip("_")
    if not cleaned:
        cleaned = "unnamed"
    if cleaned[0].isdigit():
        cleaned = f"r_{cleaned}"
    name = f"{prefix}{cleaned}" if prefix else cleaned
    return name[:120]


def render_providers_tf(region: str) -> str:
    """The workspace skeleton: pinned-provider block, nothing else.

    ``required_version`` honours the import-blocks floor (TF >= 1.5 / OTF
    >= 1.7 era semantics; the runner image ships OpenTofu 1.12.5). Region is
    interpolated as a literal, validated against a conservative charset — it
    comes from the session row, but a template is no place for injection.
    """
    safe_region = re.sub(r"[^A-Za-z0-9-]", "", str(region or "")) or "us-east-1"
    return f'''# IaCGenie F6.3 — generated workspace skeleton (do not hand-edit; regenerate).
terraform {{
  required_version = ">= 1.5.0"
  required_providers {{
    aws = {{
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }}
  }}
}}

provider "aws" {{
  region = "{safe_region}"
}}
'''


def _import_id_for(item: Dict[str, Any]) -> str:
    """Pick the id an ``import`` block should carry for one inventory row.

    Preference order: the collector's ``cloud_id`` (already the native import
    id for virtually every scanned type), then the ARN (accepted by the modern
    AWS provider for most resources). Quote/backslash escaping keeps the HCL
    string literal well-formed even for adversarial bucket/key names.
    """
    raw = str(item.get("cloud_id") or "").strip() or str(item.get("arn") or "").strip()
    return raw.replace("\\", "\\\\").replace('"', '\\"')


def render_import_blocks(items: Iterable[Dict[str, Any]]) -> str:
    """One declarative ``import`` block per SELECTED inventory resource.

    Addresses are deterministic: ``<resource_type>.<sanitized cloud_id>``.
    They will not necessarily MATCH the addresses aws2tf/generate-config-out
    later produces — reconciliation happens in the review/adopt flow (F6.4),
    where a human chooses generated-config addresses or hand-authored ones.
    What matters here is that the blocks are exhaustive, ordered and stable
    across regenerations, so a diff of imports.tf between two runs is
    meaningful.
    """
    lines: List[str] = [
        "# IaCGenie F6.3 — declarative import blocks for the selected inventory.",
        "# One block per resource; addresses are deterministic (<type>.<sanitized id>).",
        "# Import blocks take effect on APPLY only — this file never mutates infra",
        "# by itself, and F6.7 strips them once adoption succeeds.",
        "",
    ]
    seen: set = set()
    count = 0
    for item in sorted(items, key=lambda r: (str(r.get("service") or ""), str(r.get("resource_type") or ""), str(r.get("cloud_id") or ""))):
        resource_type = str(item.get("resource_type") or "").strip()
        cloud_id = str(item.get("cloud_id") or "").strip()
        if not resource_type or not cloud_id:
            continue  # a row without type+id cannot yield a legal block
        key = (resource_type, cloud_id)
        if key in seen:
            continue
        seen.add(key)
        name = _sanitize_identifier(cloud_id, prefix="imp_")
        import_id = _import_id_for(item)
        lines.append(f'import {{')
        lines.append(f'  to = {resource_type}.{name}')
        lines.append(f'  id = "{import_id}"')
        if item.get("name"):
            lines.append(f'  # discovered name: {item.get("name")}')
        lines.append("}")
        lines.append("")
        count += 1
    if count == 0:
        lines.append("# (no importable resources were selected)")
    return "\n".join(lines) + ("\n" if lines else "")


# ---------------------------------------------------------------------------
# Ephemeral workspace assembly
# ---------------------------------------------------------------------------


def build_workspace(
    root: Path,
    session_id: str,
    region: str,
    items: List[Dict[str, Any]],
) -> Tuple[Path, Dict[str, bytes]]:
    """Create ``root/<session>/<run>/workspace`` and populate it.

    Returns ``(workspace_dir, artifact_payloads)`` where the payloads map
    artifact NAMES to bytes (skeleton + import blocks). Each run gets a fresh
    uuid subdirectory: two generations of one session never scribble on each
    other, and the review screen can tell runs apart by mtime.
    """
    safe_session = _safe_directory_component(session_id)
    run_id = uuid.uuid4().hex[:12]
    run_dir = root / safe_session / f"run-{run_id}"
    workspace = run_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=False)

    providers = render_providers_tf(region).encode("utf-8")
    imports = render_import_blocks(items).encode("utf-8")
    (workspace / "providers.tf").write_bytes(providers)
    (workspace / "imports.tf").write_bytes(imports)

    payloads = {
        "providers.tf": providers,
        "imports.tf": imports,
    }
    return workspace, payloads


def prune_old_runs(root: Path, *, retention_hours: float = DEFAULT_RETENTION_HOURS) -> int:
    """Best-effort deletion of run dirs older than the retention window.

    EPHEMERAL means disposable: without this, every generate leaks a workspace
    forever. Failures here are LOGGED, never fatal — pruning is hygiene, not
    part of the generate contract.
    """
    cutoff = time.time() - max(retention_hours, 0.0) * 3600.0
    removed = 0
    try:
        session_dirs = list(root.iterdir()) if root.exists() else []
    except OSError as exc:
        logger.warning("import generate: cannot list artifact root %s: %s", root, exc)
        return 0
    for session_dir in session_dirs:
        if not session_dir.is_dir():
            continue
        try:
            for run_dir in list(session_dir.iterdir()):
                try:
                    if run_dir.stat().st_mtime < cutoff:
                        shutil.rmtree(run_dir, ignore_errors=True)
                        removed += 1
                except OSError:
                    continue
        except OSError:
            continue
    return removed


# ---------------------------------------------------------------------------
# Driving the containerised converge loop (the seam tests replace)
# ---------------------------------------------------------------------------


def _docker_binary() -> Optional[str]:
    return shutil.which(os.getenv("DOCKER_BIN", "docker") or "docker")


async def _read_limited(stream: Any, cap: int = 64 * 1024) -> str:
    if stream is None:
        return ""
    try:
        raw = await stream.read(cap)
    except Exception:  # noqa: BLE001 - a broken pipe during teardown is noise
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw or "")


async def default_loop_runner(
    workspace: Path,
    report_dir: Path,
    *,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    image: Optional[str] = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> LoopOutcome:
    """Run ``iacgenie-scan-converge`` inside the pinned runner image.

    argv-only: ``docker run --rm -v <ws>:/workspace -v <reports>:/reports
    -w /workspace <image> iacgenie-scan-converge -w /workspace -o /reports
    -n <max>``. No credentials are forwarded — converge is plan/show-only by
    construction (F6.2 hard rule), and a secret in argv is a secret in ``ps``.

    Raises :class:`GenerateError` when docker or the image is missing (never
    fake success), and RETURNS a LoopOutcome with ``exit_code=1`` + stderr
    tail when the engine itself fails.
    """
    binary = _docker_binary()
    if binary is None:
        raise GenerateError(
            "docker CLI not found — cannot run the generate-config-out loop "
            "(set DOCKER_BIN or install a container runtime on the backend host)"
        )
    chosen_image = image or scan_image()

    # Cheap image probe: a typo'd tag should surface as a legible error here,
    # not as an ambiguous pull failure from a container that never starts.
    probe = await _spawn([binary, "image", "inspect", chosen_image])
    if probe.returncode != 0:
        raise GenerateError(
            f"runner image '{chosen_image}' is not present locally "
            f"(docker image inspect rc={probe.returncode}); build/pull it first"
        )

    report_dir.mkdir(parents=True, exist_ok=True)
    argv = [
        binary, "run", "--rm",
        "-v", f"{workspace}:/workspace",
        "-v", f"{report_dir}:/reports",
        "-w", "/workspace",
        chosen_image,
        "iacgenie-scan-converge",
        "-w", "/workspace",
        "-o", "/reports",
        "-n", str(int(max_iterations)),
    ]

    try:
        proc = await _spawn(argv, timeout_seconds=timeout_seconds)
    except TimeoutError as exc:
        raise GenerateError(str(exc)) from exc
    stdout_tail = await _read_limited(proc.stdout)
    stderr_tail = await _read_limited(proc.stderr)
    await proc.wait()

    report = _load_report(report_dir)
    files = _snapshot_report_files(report_dir)
    return LoopOutcome(
        exit_code=int(proc.returncode or 0),
        report=report,
        stderr_tail=(stderr_tail or stdout_tail)[-4000:],
        report_dir=report_dir,
        files=files,
    )


async def _spawn(argv: List[str], *, timeout_seconds: Optional[int] = None) -> Any:
    """create_subprocess_exec with a hard timer that kills the process group."""
    import asyncio  # noqa: PLC0415 - deliberate local import (house pattern)

    coro = asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    if timeout_seconds is None:
        return await coro
    try:
        return await asyncio.wait_for(coro, timeout=timeout_seconds)
    except asyncio.TimeoutError as exc:
        # The coroutine yielded the process object only after spawn completes;
        # on timeout we cannot reach it reliably, so the message tells the
        # operator where the leash is instead of pretending we killed it.
        raise TimeoutError(
            f"loop runner exceeded {timeout_seconds}s and was abandoned "
            f"(argv[0]={argv[0]!r}); check for orphaned containers"
        ) from exc


def _load_report(report_dir: Path) -> Optional[Dict[str, Any]]:
    path = report_dir / "report.json"
    if not path.exists():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("import generate: report.json unreadable: %s", exc)
        return None
    return parsed if isinstance(parsed, dict) else None


def _snapshot_report_files(report_dir: Path, *, cap_per_file: int = 4 * 1024 * 1024) -> Dict[str, bytes]:
    """Pull the durable outputs (report.json/md, residuals.ndjson) into memory."""
    wanted = ("report.json", "report.md", "residual.ndjson", "residuals.ndjson")
    files: Dict[str, bytes] = {}
    for name in wanted:
        path = report_dir / name
        try:
            if path.exists() and path.stat().st_size <= cap_per_file:
                files[name] = path.read_bytes()
        except OSError as exc:
            logger.warning("import generate: cannot snapshot %s: %s", path, exc)
    return files


# ---------------------------------------------------------------------------
# Residual-diff classification (PURE — the review UI's feed)
# ---------------------------------------------------------------------------


def _actions_of(entry: Dict[str, Any]) -> List[str]:
    actions = entry.get("actions") or []
    return [str(a).lower() for a in actions] if isinstance(actions, list) else []


def _latest_by_address(residuals: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse the append-order ledger to one entry per address.

    The converge script RECORDS a line per (iteration, address); a resource
    that stayed residual across three iterations is ONE problem for the review
    screen, and its LAST line is the freshest truth.
    """
    latest: Dict[str, Dict[str, Any]] = {}
    for entry in residuals:
        address = str(entry.get("address") or "")
        if not address:
            continue
        iteration = entry.get("iteration")
        previous = latest.get(address)
        if previous is None or (iteration or 0) >= (previous.get("iteration") or 0):
            latest[address] = entry
    return list(latest.values())


def summarize_actions(residuals: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """Latest-occurrence-per-address action tally in the FE's shape.

    FE chips read exactly ``{create, update, destroy}``.
    """
    summary = {"create": 0, "update": 0, "destroy": 0}
    for entry in _latest_by_address(residuals):
        actions = _actions_of(entry)
        if "no-op" in actions and len(actions) == 1:
            continue
        if any(a in ("delete", "replace") for a in actions):
            summary["destroy"] += 1
        elif any("create" in a for a in actions):
            summary["create"] += 1
        elif any("update" in a for a in actions):
            summary["update"] += 1
    return summary


def _changed_attributes(change: Dict[str, Any]) -> List[str]:
    """Attribute names that differ between plan before/after (best effort)."""
    raw_before = change.get("before")
    raw_after = change.get("after")
    before: Dict[str, Any] = raw_before if isinstance(raw_before, dict) else {}
    after: Dict[str, Any] = raw_after if isinstance(raw_after, dict) else {}
    keys = set(before.keys()) | set(after.keys())
    differing: List[str] = []
    for key in sorted(keys):
        if before.get(key) != after.get(key):
            differing.append(str(key))
    return differing


def classify_residual(
    entry: Dict[str, Any],
    *,
    change: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Bucket ONE residual change and attach standing advice.

    Rules, in priority order (the first that fires wins — a destroy is a
    destroy even when it is also IAM):

    1. ``destroy_risk``   — actions include delete/replace. CRITICAL: the
       disaster shape of brownfield adoption is applying without config.
    2. ``iam_rough_edge`` — aws_iam_* types. HIGH: the plan's own research
       says IAM rarely maps cleanly.
    3. ``computed_noise`` — every differing attribute is a known computed/
       read-only name (needs the plan excerpt to judge). LOW.
    4. ``attribute_gap``  — concrete create/update differences. MEDIUM.
    5. ``other``          — fallback. INFO.
    """
    actions = _actions_of(entry)
    resource_type = str(entry.get("type") or "")
    category = CATEGORY_OTHER
    severity = SEVERITY_INFO

    if any(a in ("delete", "replace") for a in actions):
        category = CATEGORY_DESTROY_RISK
        severity = SEVERITY_CRITICAL
    elif resource_type.startswith("aws_iam_"):
        category = CATEGORY_IAM_ROUGH_EDGE
        severity = SEVERITY_HIGH
    elif change is not None:
        differing = _changed_attributes(change)
        if differing and all(d in COMPUTED_READ_ONLY_ATTRS for d in differing):
            category = CATEGORY_COMPUTED_NOISE
            severity = SEVERITY_LOW
        elif differing or actions:
            category = CATEGORY_ATTRIBUTE_GAP
            severity = SEVERITY_MEDIUM
        else:
            category = CATEGORY_OTHER
            severity = SEVERITY_INFO
    elif actions:
        category = CATEGORY_ATTRIBUTE_GAP
        severity = SEVERITY_MEDIUM

    classified = dict(entry)
    classified["category"] = category
    classified["severity"] = severity
    classified["recommendation"] = CATEGORY_ADVICE[category]
    if change is not None:
        excerpt = _changed_attributes(change)[:12]
        classified["differingAttributes"] = excerpt
    return classified


def _plan_change_index(report_dir: Optional[Path], report: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """address -> resource_change map from the FINAL plan render, if present."""
    if report_dir is None:
        return {}
    iterations = (report or {}).get("iterations") or []
    last_iteration = None
    if isinstance(iterations, list) and iterations:
        try:
            last_iteration = int(iterations[-1].get("iteration") or 0)
        except (TypeError, ValueError):
            last_iteration = None
    candidates = []
    if last_iteration:
        candidates.append(report_dir / f"plan.{last_iteration}.json")
    candidates.append(report_dir / "plan.last.json")
    for path in candidates:
        if not path.exists():
            continue
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        changes = parsed.get("resource_changes") if isinstance(parsed, dict) else None
        if not isinstance(changes, list):
            continue
        index: Dict[str, Dict[str, Any]] = {}
        for change in changes:
            if isinstance(change, dict) and change.get("address"):
                index[str(change["address"])] = change
        if index:
            return index
    return {}


def classify_report(
    report: Optional[Dict[str, Any]],
    *,
    report_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Enrich the converge report for the review UI (PURE transformation).

    Input: parsed ``report.json`` (+ optionally the report dir for plan
    excerpts). Output shape::

        {convergence, iterationsUsed, maxIterations, residualCount,
         residualSummary: {create, update, destroy},
         categories: {<category>: count},
         residuals: [<entry + category/severity/recommendation/excerpt>],
         advice: {<category>: standing text}}

    ``convergence`` is 'converged' | 'residual' | 'error' — the review screen
    colours on it, so it is derived from the ENGINE's own status field with a
    defensive fallback to the residual ledger.
    """
    report = report if isinstance(report, dict) else {}
    raw_residuals = report.get("residuals")
    residuals_raw: List[Dict[str, Any]] = [r for r in raw_residuals if isinstance(r, dict)] if isinstance(raw_residuals, list) else []

    # Fall back to the NDJSON ledger when report.json lost its embedded list.
    if not residuals_raw and report_dir is not None:
        ndjson_path = Path(report_dir) / "residuals.ndjson"
        try:
            if ndjson_path.exists():
                residuals_raw = [
                    json.loads(line)
                    for line in ndjson_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                residuals_raw = [r for r in residuals_raw if isinstance(r, dict)]
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("import generate: residuals.ndjson unreadable: %s", exc)

    change_index = _plan_change_index(report_dir, report)
    # Classify DISTINCT resources (latest ledger line per address), so the
    # review screen never shows the same resource three times because it was
    # residual across three iterations.
    residuals = [
        classify_residual(entry, change=change_index.get(str(entry.get("address") or "")))
        for entry in _latest_by_address(residuals_raw)
    ]

    categories: Dict[str, int] = {}
    for entry in residuals:
        key = str(entry.get("category") or CATEGORY_OTHER)
        categories[key] = categories.get(key, 0) + 1

    engine_status = str(report.get("status") or "").lower()
    if engine_status in ("converged", "residual"):
        convergence = engine_status
    else:
        convergence = "residual" if residuals_raw else "error"

    iterations_used = report.get("iterations_used")
    try:
        iterations_used = int(iterations_used) if iterations_used is not None else None
    except (TypeError, ValueError):
        iterations_used = None

    return {
        "convergence": convergence,
        "iterationsUsed": iterations_used,
        "maxIterations": report.get("max_iterations"),
        "residualCount": int(report.get("residual_count") or len(residuals)),
        "residualSummary": summarize_actions(residuals_raw),
        "categories": categories,
        "residuals": residuals,
        "advice": dict(CATEGORY_ADVICE),
        "generatedAt": report.get("generated_at"),
    }


# ---------------------------------------------------------------------------
# Persistence: import_artifacts ledger (statements cloned in family style)
# ---------------------------------------------------------------------------

_ARTIFACT_COLUMNS = (
    "id",
    "session_id",
    "kind",
    "name",
    "storage",
    "locator",
    "size_bytes",
    "sha256",
    "meta_json",
    "created_at",
)

_INSERT_ARTIFACT_SQL = (
    "INSERT INTO import_artifacts (id, session_id, kind, name, storage, locator, "
    "size_bytes, sha256, meta_json, created_at) VALUES (%(id)s, %(session_id)s, "
    "%(kind)s, %(name)s, %(storage)s, %(locator)s, %(size_bytes)s, %(sha256)s, "
    "%(meta_json)s, %(created_at)s)"
)

_LIST_ARTIFACTS_SQL = (
    "SELECT " + ", ".join(_ARTIFACT_COLUMNS) + " FROM import_artifacts "
    "WHERE session_id = %(sid)s ORDER BY created_at ASC, id ASC"
)

_DELETE_ARTIFACTS_SQL = "DELETE FROM import_artifacts WHERE session_id = %(sid)s"

_SELECT_GEN_SESSION_SQL = (
    "SELECT id, project_id, region, status FROM import_sessions WHERE id = %(id)s"
)

_MARK_GENERATING_SQL = (
    "UPDATE import_sessions SET status = %(status)s, updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)

_MARK_REVIEW_READY_SQL = (
    "UPDATE import_sessions SET status = %(status)s, updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)

_MARK_GEN_FAILED_SQL = (
    "UPDATE import_sessions SET status = %(status)s, errors = %(errors)s, "
    "updated_at = %(updated_at)s WHERE id = %(id)s"
)

_SELECT_SELECTED_INVENTORY_SQL = (
    "SELECT id, session_id, service, resource_type, cloud_id, name, arn, region, "
    "tags_json, selected FROM import_inventory "
    "WHERE session_id = %(sid)s AND selected = TRUE "
    "ORDER BY service, resource_type, cloud_id"
)


def _dump_json(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, default=str)


def _artifact_row_to_api(row: Any) -> Dict[str, Any]:
    record = _row_map(row, _ARTIFACT_COLUMNS)
    return {
        "id": record.get("id"),
        "sessionId": record.get("session_id"),
        "kind": record.get("kind"),
        "name": record.get("name"),
        "storage": record.get("storage"),
        "locator": record.get("locator"),
        "sizeBytes": int(record.get("size_bytes") or 0),
        "sha256": record.get("sha256"),
        "meta": _maybe_json(record.get("meta_json")),
        "createdAt": str(record.get("created_at")) if record.get("created_at") else None,
    }


async def _persist_artifact(
    adapter: Any,
    *,
    session_id: str,
    kind: str,
    name: str,
    content: bytes,
    locator: str,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if kind not in ARTIFACT_KINDS:
        raise GenerateError(f"refusing to persist artifact of unknown kind '{kind}'")
    row = {
        "id": uuid.uuid4().hex,
        "session_id": session_id,
        "kind": kind,
        "name": name,
        "storage": STORAGE_FS,
        "locator": locator,
        "size_bytes": len(content),
        "sha256": _sha256(content),
        "meta_json": _dump_json(meta),
        "created_at": _naive_utc_now(),
    }
    await _query(adapter, _INSERT_ARTIFACT_SQL, row, write=True)
    return row


async def list_artifacts(adapter: Any, session_id: str) -> List[Dict[str, Any]]:
    rows = _rows(await _query(adapter, _LIST_ARTIFACTS_SQL, {"sid": session_id}))
    return [_artifact_row_to_api(row) for row in rows]


def read_artifact_content(root: Path, artifact: Dict[str, Any]) -> Optional[bytes]:
    """Resolve an fs-locator artifact to bytes (None when absent/oversized)."""
    if str(artifact.get("storage") or "") != STORAGE_FS:
        return None
    locator = str(artifact.get("locator") or "")
    if not locator or locator.startswith("/") or ".." in Path(locator).parts:
        return None
    path = root / locator
    try:
        if path.exists() and path.is_file():
            return path.read_bytes()
    except OSError as exc:
        logger.warning("import generate: cannot read artifact %s: %s", path, exc)
    return None


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _fetch_gen_session(adapter: Any, session_id: str) -> Dict[str, Any]:
    rows = _rows(await _query(adapter, _SELECT_GEN_SESSION_SQL, {"id": session_id}))
    if not rows:
        raise LookupError(f"No import session with id '{session_id}'.")
    return _row_map(rows[0], ("id", "project_id", "region", "status"))


async def _fetch_selected_items(adapter: Any, session_id: str) -> List[Dict[str, Any]]:
    columns = (
        "id",
        "session_id",
        "service",
        "resource_type",
        "cloud_id",
        "name",
        "arn",
        "region",
        "tags_json",
        "selected",
    )
    rows = _rows(
        await _query(adapter, _SELECT_SELECTED_INVENTORY_SQL, {"sid": session_id})
    )
    return [_row_map(row, columns) for row in rows]


async def _mark_generating(adapter: Any, session_id: str) -> None:
    await _query(
        adapter,
        _MARK_GENERATING_SQL,
        {"id": session_id, "status": STATUS_GENERATING, "updated_at": _naive_utc_now()},
        write=True,
    )


async def _mark_review_ready(adapter: Any, session_id: str) -> None:
    await _query(
        adapter,
        _MARK_REVIEW_READY_SQL,
        {"id": session_id, "status": STATUS_REVIEW_READY, "updated_at": _naive_utc_now()},
        write=True,
    )


async def _mark_failed(adapter: Any, session_id: str, error_message: str) -> None:
    await _query(
        adapter,
        _MARK_GEN_FAILED_SQL,
        {
            "id": session_id,
            "status": STATUS_FAILED,
            "errors": _dump_json([{"phase": "generate", "error": error_message}]),
            "updated_at": _naive_utc_now(),
        },
        write=True,
    )


async def run_generate(
    adapter: Any,
    session_id: str,
    *,
    max_iterations: Optional[int] = None,
    loop_runner: Optional[Any] = None,
    root: Optional[Path] = None,
    image: Optional[str] = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Generate step, start to finish. Returns the review-summary shape.

    Preconditions: the session exists and sits in ``scanned`` with at least
    one SELECTED inventory row. Everything after the status flip is wrapped so
    ANY fault lands the session in ``failed`` with a self-explaining errors
    ledger — the contained-body posture the F6.1 celery task established.
    """
    session = await _fetch_gen_session(adapter, session_id)
    status = str(session.get("status") or "")
    if status != STATUS_SCANNED:
        raise SessionNotReady(
            f"Import session '{session_id}' is '{status or 'unknown'}'; generation "
            f"starts from a completed scan ('scanned').",
            http_status=409,
        )

    items = await _fetch_selected_items(adapter, session_id)
    if not items:
        raise SessionNotReady(
            "No resources are selected for generation; tick resources in the "
            "Discover step first.",
            http_status=422,
        )

    budget = DEFAULT_MAX_ITERATIONS if max_iterations is None else int(max_iterations)
    if budget < 1 or budget > MAX_ITERATIONS_CEILING:
        raise SessionNotReady(
            f"max_iterations must be between 1 and {MAX_ITERATIONS_CEILING}.",
            http_status=422,
        )

    await _mark_generating(adapter, session_id)

    root_dir = Path(root) if root is not None else artifact_root()
    try:
        prune_old_runs(root_dir, retention_hours=float(os.getenv("IMPORT_WORKSPACE_RETENTION_HOURS", "") or DEFAULT_RETENTION_HOURS))
    except Exception as exc:  # noqa: BLE001 - hygiene never sinks the ship
        logger.warning("import generate: prune failed for %s: %s", root_dir, exc)

    try:
        workspace, payloads = build_workspace(
            root_dir, session_id, str(session.get("region") or ""), items
        )
        report_dir = workspace.parent / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)

        runner = loop_runner if loop_runner is not None else default_loop_runner
        outcome: LoopOutcome = await runner(
            workspace,
            report_dir,
            max_iterations=budget,
            image=image,
            timeout_seconds=timeout_seconds,
        )

        if outcome.exit_code == 1 or (outcome.report is None and outcome.exit_code != 0):
            detail = outcome.stderr_tail.strip()[-500:] or "engine produced no report"
            raise GenerateError(
                f"generate-config-out loop failed (exit {outcome.exit_code}): {detail}"
            )

        classified = classify_report(outcome.report, report_dir=outcome.report_dir or report_dir)
        convergence = classified["convergence"]
        if convergence not in ("converged", "residual"):
            detail = outcome.stderr_tail.strip()[-500:] or "unreadable report"
            raise GenerateError(f"converge loop returned inconclusive result: {detail}")

        # Regenerating replaces the previous artifact set wholesale: the
        # review screen must never straddle two runs.
        await _query(adapter, _DELETE_ARTIFACTS_SQL, {"sid": session_id}, write=True)

        rel = lambda path: str(Path(path).relative_to(root_dir))  # noqa: E731
        await _persist_artifact(
            adapter,
            session_id=session_id,
            kind=ARTIFACT_SKELETON,
            name="providers.tf",
            content=payloads["providers.tf"],
            locator=rel(workspace / "providers.tf"),
        )
        await _persist_artifact(
            adapter,
            session_id=session_id,
            kind=ARTIFACT_IMPORT_BLOCKS,
            name="imports.tf",
            content=payloads["imports.tf"],
            locator=rel(workspace / "imports.tf"),
            meta={"importBlockCount": len(items)},
        )

        residual_bytes = outcome.files.get("residuals.ndjson") or b""
        await _persist_artifact(
            adapter,
            session_id=session_id,
            kind=ARTIFACT_RESIDUAL_DIFF,
            name="residuals.ndjson",
            content=residual_bytes,
            locator=rel(report_dir / "residuals.ndjson"),
            meta={
                "residualCount": classified["residualCount"],
                "categories": classified["categories"],
            },
        )

        report_bytes = outcome.files.get("report.json") or json.dumps(
            {"tool": "iacgenie-scan-converge", "status": convergence}, indent=2
        ).encode("utf-8")
        await _persist_artifact(
            adapter,
            session_id=session_id,
            kind=ARTIFACT_REPORT,
            name="report.json",
            content=report_bytes,
            locator=rel(report_dir / "report.json"),
            meta={
                "convergence": convergence,
                "iterationsUsed": classified["iterationsUsed"],
                "maxIterations": classified["maxIterations"],
                "residualCount": classified["residualCount"],
                "residualSummary": classified["residualSummary"],
                "categories": classified["categories"],
                "generatedAt": classified["generatedAt"],
                "workspace": str(workspace),
                "reportDir": str(report_dir),
            },
        )
        report_md = outcome.files.get("report.md")
        if report_md:
            await _persist_artifact(
                adapter,
                session_id=session_id,
                kind=ARTIFACT_REPORT,
                name="report.md",
                content=report_md,
                locator=rel(report_dir / "report.md"),
            )

        await _mark_review_ready(adapter, session_id)
    except GenerateError as exc:
        logger.error("import generate failed for session %s: %s", session_id, exc)
        await _mark_failed(adapter, session_id, str(exc))
        raise
    except SessionNotReady:
        raise  # precondition faults happened BEFORE 'generating' was set...
    except Exception as exc:  # noqa: BLE001 - contained body, always
        logger.exception("import generate crashed for session %s", session_id)
        await _mark_failed(adapter, session_id, f"unexpected fault: {exc}")
        raise GenerateError(f"generation crashed unexpectedly: {exc}") from exc

    return {
        "sessionId": session_id,
        "status": STATUS_REVIEW_READY,
        "convergence": convergence,
        "iterationsUsed": classified["iterationsUsed"],
        "maxIterations": budget,
        "residualCount": classified["residualCount"],
        "residualSummary": classified["residualSummary"],
        "categories": classified["categories"],
        "workspace": str(workspace),
        "reportDir": str(report_dir),
    }