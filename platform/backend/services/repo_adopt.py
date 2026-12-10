# SPDX-License-Identifier: MPL-2.0
"""F6.5 — code-adoption path: bring YOUR OWN IaC repository under governance.

Design step 2 of EVOLUTION-PLAN F6. F6.1/F6.3 walk one direction: discover live
resources, GENERATE configuration for them, offer import blocks. This module
walks the other one. An operator points the platform at a Gitea repository,
branch and directory; the platform COLLECTS the OpenTofu/Terraform files living
there, evaluates them in a SANDBOX (``tofu init`` / ``validate`` / ``plan``
inside the pinned runner image), produces a PROVIDER-VERSION MISMATCH REPORT,
offers import-block generation WHENEVER the project turns out to have live
resources behind coordinates the operator supplied, and finally records the
HUMAN's ``adopt_as_is`` versus ``regenerate`` decision.

===========================================================  ==========================
Phase                                                        Where it lives
===========================================================  ==========================
Choose which files matter                                    :func:`select_iac_files`
Read the declarations (required_version/providers)           :func:`parse_provider_requirements`
Judge them against the platform baselines                    :func:`assess_provider_report`
Collect the bytes                                            :func:`default_fetcher`
Prove the code initializes/plans in the pinned image        :func:`default_sandbox_runner`
Ask whether an import offer makes sense                     :func:`compute_import_offer`
Merge everything into the persisted report                   :func:`assemble_report`
Own the row lifecycle                                        :func:`run_evaluation`,
                                                             :func:`record_decision`
===========================================================  ==========================

HOUSE RULES OBSERVED (same family as services.import_generate):

* ARGV-ONLY SUBPROCESSES. Sandbox legs go through
  :func:`asyncio.create_subprocess_exec`; no shell string is ever assembled.
  NO CREDENTIAL ENVIRONMENT IS FORWARDED into any container - the legs are
  init/validate/plan by construction, and a secret in argv or in the container
  environment is a secret leaked twice.
* NEVER FAKE SUCCESS. No Gitea, no tree, no docker, no image, no parsable
  declaration => :class:`RepoAdoptError`, the row goes ``failed`` and the
  ``errors`` ledger explains itself. A verdict nobody earned is worse than no
  verdict.
* SECRETS NEVER ENTER THE SANDBOX. ``*.tfvars``/``*.tfvars.json`` are excluded
  at selection time (alongside state files, the ``.terraform`` cache and dot
  paths) and every exclusion is LEDGERED, because "we chose not to look at
  these files" is information a reviewer deserves.
* DB ACCESS GOES THROUGH the F6.1 helpers (:func:`services.import_discovery.
  _query` et al.) - one statement vocabulary for the whole import family.
* DECISIONS BELONG TO HUMANS. This module never picks adopt-vs-regenerate; it
  records whoever picked, when, and why, and REFUSES to overwrite it.

WHAT THIS MODULE DELIBERATELY DOES NOT DO: it never APPLIES anything (plan is
the furthest leg, and there is no apply verb in this file at all), never MUTATES
the repository (the forge is read-only here), never forwards credentials, never
strips import blocks (F6.7) and never performs the state-moving adoption
(F6.4 remains the mutation path). The report advises; the human decides.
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
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services import gitea_client as _gitea
from services import import_discovery as _discovery

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary (mirrored by the CHECK constraints in migration 037)
# ---------------------------------------------------------------------------

#: Lifecycle of one evaluation row. ``pending`` is the router's insert,
#: ``evaluating`` the worker's claim, the last two terminal.
STATUS_PENDING = "pending"
STATUS_EVALUATING = "evaluating"
STATUS_EVALUATED = "evaluated"
STATUS_FAILED = "failed"

#: The two outcomes a human may record, and nothing else. A third word would
#: describe a workflow this platform does not implement yet.
DECISION_ADOPT_AS_IS = "adopt_as_is"
DECISION_REGENERATE = "regenerate"
DECISIONS = (DECISION_ADOPT_AS_IS, DECISION_REGENERATE)

#: Runner image carrying OpenTofu + the platform scripts. Tag composes from the
#: shared RUNNER_VERSION pin exactly like services.import_generate.scan_image.
DEFAULT_BASE_IMAGE = "iacgenie-runner-base"
DEFAULT_RUNNER_VERSION = "1.0.0"

#: Wall-clock budget for ONE docker leg. Three legs run sequentially, so a
#: pathological repo can consume thrice this - bounded, never infinite.
DEFAULT_TIMEOUT_SECONDS = 900

#: Age (hours) after which a previous run's workspace is pruned. EPHEMERAL
#: means disposable, not immortal (same rule as the F6.3 artifact root).
DEFAULT_RETENTION_HOURS = 24

#: Runaway guards. Two hundred files is far more IaC than one directory
#: reasonably holds; the caps exist so a mis-pointed adoption cannot drag a
#: gigabyte of unrelated binaries into a container.
MAX_FILES = 200
MAX_PER_FILE_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024

#: Import blocks landed in Terraform >= 1.5 / OpenTofu >= 1.7. Anything older
#: cannot express them, so the platform will not pretend compatibility.
PLATFORM_TOFU_FLOOR = "1.7.0"

#: Minimum provider constraint the platform accepts as CURRENT, per registry
#: source. Deliberately short: a baseline for every provider would be a
#: maintenance liability dressed as knowledge, and an absent entry is reported
#: honestly as ``unknown_source`` rather than guessed at.
PROVIDER_BASELINE: Dict[str, str] = {"hashicorp/aws": ">= 5.0"}

#: Substrings (compared LOWERCASED against combined leg output) that betray a
#: credential problem rather than a configuration problem. Matching on FRAGMENTS
#: on purpose: providers phrase denial dozens of ways and none of them are
#: stable across releases.
AUTH_FAILURE_MARKERS = frozenset(
    {
        "nocredentialproviders",
        "accessdenied",
        "unauthorizedoper",
        "authfailure",
        "invalidclienttoken",
        "expiredtoken",
        "sts:assumerole",
        "operation error sts",
        "login failed",
        "not authorized to perform",
    }
)

#: Identifier hygiene for evaluation-scoped directory names (cm_runner's rule,
#: copied from services.import_generate).
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: Character whitelist for materialised repo paths. Looser than
#: ``_SAFE_COMPONENT`` on purpose (real-world filenames lead with underscores
#: and digits) but strict enough that nothing exotic - null bytes, spaces,
#: unicode confusables, separators - can reach the filesystem.
_UNSAFE_PATH_CHARACTER = re.compile(r"[^A-Za-z0-9._+-]")

#: File extensions that constitute IaC for this path.
IAC_SUFFIXES = (".tf", ".tofu")

#: Schema version stamped into every report. Bumped when the SHAPE changes, so
#: an old persisted report can still be recognised by a newer reader.
REPORT_SCHEMA_VERSION = 1

#: Platform OpenTofu assumed when the environment does not say otherwise (the
#: version baked into the runner image).
DEFAULT_PLATFORM_TOFU_VERSION = "1.12.5"

#: How much of a leg's output the report keeps. Enough to diagnose, small
#: enough that twenty evaluations do not fill the database.
TAIL_CHARACTERS = 4000

#: Ledger reason token signalling the selection cap fired. It RIDES IN THE
#: LEDGER so the fetch seam can stay a two-element ``(files, ledger)`` contract
#: while the orchestration still learns that the sample was cut short.
TRUNCATION_LEDGER_REASON = "truncated-selection"

#: Standing copy for the import offer's two negative cases (stable strings: the
#: FE renders them verbatim and they are the whole explanation).
IMPORT_OFFER_NO_COORDINATES = (
    "no cloud account coordinates were supplied with the adoption request; "
    "supply cloudAccountRef+region to check for live resources"
)
IMPORT_OFFER_NO_SCANS = (
    "no completed live-resource scan found for this project; run the Import "
    "wizard's Discover step first"
)
IMPORT_OFFER_HINT = (
    "Start F6.3 generation on a candidate session "
    "(POST /api/import/sessions/{id}/generate) to emit import blocks for the "
    "brought-in code."
)

#: Sandbox verdicts (closed set; the FE colours on these).
SANDBOX_VERDICT_VALID_AND_PLANNED = "valid_and_planned"
SANDBOX_VERDICT_NEEDS_CREDENTIALS = "valid_plan_needs_credentials"
SANDBOX_VERDICT_INVALID_PLAN = "invalid_plan"
SANDBOX_VERDICT_INVALID_CONFIG = "invalid_config"
SANDBOX_VERDICT_INIT_FAILED = "init_failed"

#: Per-leg statuses.
LEG_OK = "ok"
LEG_FAILED = "failed"
LEG_SKIPPED = "skipped"
LEG_BLOCKED_CREDENTIALS = "blocked_credentials"


class RepoAdoptError(RuntimeError):
    """Mechanical fault while evaluating (forge, docker, image, unparsable).

    The orchestration catches this, marks the row ``failed`` and lets the
    router translate it into a 502 - the contained-body posture the F6.1/F6.3
    tasks established.
    """


class EvaluationNotFound(LookupError):
    """Nobody has ever pointed an adoption at this id (-> 404)."""


class DecisionInvalid(ValueError):
    """The requested decision cannot be recorded RIGHT NOW.

    Carries an ``http_status`` hint (400 for a nonsense word, 409 for a wrong
    lifecycle moment) so the router answers without re-deriving policy.
    """

    def __init__(self, message: str, *, http_status: int = 400) -> None:
        super().__init__(message)
        self.http_status = http_status


class EvaluationNotPending(ValueError):
    """The row is not in a (re-)evaluatable state (-> 409).

    Raised BEFORE the status flip, so unlike :class:`RepoAdoptError` it never
    paints a healthy row ``failed``.
    """

    def __init__(self, message: str, *, http_status: int = 409) -> None:
        super().__init__(message)
        self.http_status = http_status


# ---------------------------------------------------------------------------
# Small shared helpers (intra-family reuse, same sanction as import_generate)
# ---------------------------------------------------------------------------

_naive_utc_now = _discovery._naive_utc_now  # noqa: SLF001
_maybe_json = _discovery._maybe_json  # noqa: SLF001
_rows = _discovery._rows  # noqa: SLF001
_row_map = _discovery._row_map  # noqa: SLF001
_query = _discovery._query  # noqa: SLF001


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dump_json(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, default=str)


def _safe_directory_component(value: str) -> str:
    """Reject anything that could escape the adoption root or confuse ``ls``."""
    candidate = str(value or "").strip()
    if not _SAFE_COMPONENT.match(candidate):
        raise RepoAdoptError(
            f"'{value}' is not usable as a directory/component name "
            "(expected ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$)"
        )
    return candidate


def adoption_root() -> Path:
    """Where ephemeral sandboxes live (env-overridable, like the F6.3 root)."""
    raw = os.getenv("REPO_ADOPTION_ROOT", "").strip()
    if raw:
        return Path(raw)
    return Path(tempfile.gettempdir()) / "iacgenie-repo-adoptions"


def sandbox_image() -> str:
    """Fully-qualified runner image for the sandbox legs."""
    explicit = os.getenv("REPO_ADOPT_IMAGE", "").strip()
    if explicit:
        return explicit
    version = os.getenv("IACGENIE_RUNNER_VERSION", "").strip() or DEFAULT_RUNNER_VERSION
    return f"{DEFAULT_BASE_IMAGE}:{version}"


def retention_hours() -> float:
    """Age after which previous run directories are pruned (env knob)."""
    raw = os.getenv("REPO_ADOPTION_RETENTION_HOURS", "").strip()
    try:
        return float(raw) if raw else float(DEFAULT_RETENTION_HOURS)
    except ValueError:
        logger.warning("repo adoption: REPO_ADOPTION_RETENTION_HOURS=%r is not a number", raw)
        return float(DEFAULT_RETENTION_HOURS)


def prune_old_runs(root: Path, *, retention_hours: float = DEFAULT_RETENTION_HOURS) -> int:
    """Best-effort deletion of run dirs older than the retention window.

    Local twin of services.import_generate.prune_old_runs with IDENTICAL
    semantics; duplicated rather than imported because coupling two features'
    workspaces together buys nothing and couples their cleanup bugs. Hygiene
    failures are LOGGED, never fatal.
    """
    cutoff = time.time() - max(float(retention_hours), 0.0) * 3600.0
    removed = 0
    try:
        evaluation_dirs = list(root.iterdir()) if root.exists() else []
    except OSError as exc:
        logger.warning("repo adoption: cannot list adoption root %s: %s", root, exc)
        return 0
    for evaluation_dir in evaluation_dirs:
        if not evaluation_dir.is_dir():
            continue
        try:
            for run_dir in list(evaluation_dir.iterdir()):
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
# Selection: which files in the tree are IaC worth evaluating (PURE)
# ---------------------------------------------------------------------------


def _path_segments(value: str) -> Tuple[str, ...]:
    """Normalize a repo-relative path into comparable segments.

    ``""`` and ``"."`` both mean the repository ROOT; Windows-ish separators are
    folded so a stray backslash cannot smuggle a traversal past the checks.
    """
    raw = str(value or "").strip().replace("\\", "/")
    return tuple(seg for seg in raw.split("/") if seg not in ("", "."))


def _is_under(entry_path: Tuple[str, ...], path_parts: Tuple[str, ...]) -> bool:
    """Segment-WISE containment: ``infra`` must never swallow ``infrastructure``.

    String prefix matching would happily select ``infrastructure/main.tf`` for a
    request aimed at ``infra``, which is exactly the kind of quiet overreach
    that makes a report untrustworthy.
    """
    if not entry_path:
        return False
    if not path_parts:
        return True
    return entry_path[: len(path_parts)] == path_parts


def _exclusion_reason(entry_path: str) -> Optional[str]:
    """Why this ``.tf``/``.tofu`` file is refused, or ``None`` when it is fair game.

    Order matters only for the LABEL: the first rule that fires names the
    reason a reviewer sees in the ledger.
    """
    segments = _path_segments(entry_path)
    if not segments:
        return "malformed-path"
    leaf = segments[-1].lower()
    # Checked BEFORE the generic dot rule so the ledger names the CACHE rather
    # than merely saying "it was hidden" - reviewers care about the difference.
    if any(seg == ".terraform" for seg in segments):
        return "terraform-cache"
    # Any dotted SEGMENT (directory or file) is out: .github workflows, editor
    # droppings, vendored caches. Real IaC never lives behind a dot.
    if any(seg.startswith(".") for seg in segments):
        return "hidden-path"
    if ".tfstate" in leaf:
        return "state-file"
    if leaf.endswith(".tfvars") or leaf.endswith(".tfvars.json"):
        # Variable files are where accounts, endpoints and the occasional
        # password live. They never enter the sandbox, and the ledger says so.
        return "variable-values"
    return None


def _scan_iac_candidates(
    tree_entries: Sequence[Any], path: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """Full selection pass INCLUDING the truncation verdict (internal).

    Returns ``(candidates, excluded, truncated)`` where ``candidates`` are the
    rule-surviving tree entries sorted by path (capped at :data:`MAX_FILES`),
    ``excluded`` is the ``{path, reason}`` ledger for files that DID live under
    ``path`` and DID end in ``.tf``/``.tofu`` but were refused, and ``truncated``
    says the cap bit. The public :func:`select_iac_files` hides the third
    element; the fetcher needs it.
    """
    path_parts = _path_segments(path)
    kept: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    for entry in tree_entries or ():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("type") or "").strip().lower() != "blob":
            continue  # trees, symlinks and submodules carry no bytes to read
        entry_path = str(entry.get("path") or "")
        segments = _path_segments(entry_path)
        if not segments or not _is_under(segments, path_parts):
            continue
        if not entry_path.lower().endswith(IAC_SUFFIXES):
            continue
        reason = _exclusion_reason(entry_path)
        if reason:
            excluded.append({"path": entry_path, "reason": reason})
            continue
        kept.append(dict(entry))
    kept.sort(key=lambda item: str(item.get("path") or ""))
    truncated = len(kept) > MAX_FILES
    return kept[:MAX_FILES], excluded, truncated


def select_iac_files(
    tree_entries: Sequence[Any], path: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Filter a FLAT recursive git tree down to the IaC files to evaluate.

    Args:
        tree_entries: Gitea ``git/trees`` entries (``{"path", "type", "size"?}``).
        path: Repo-relative directory holding the IaC (``""``/``"."`` = root).

    Returns:
        ``(candidates, excluded)`` - surviving entries sorted by path, and the
        exclusion ledger (``{"path", "reason"}``) naming every ``.tf``/``.tofu``
        file under ``path`` that was refused and WHY. Honesty about omissions is
        the point: a report claiming "this repo plans cleanly" must disclose
        that it never looked at ``prod.tfvars``.
    """
    candidates, excluded, _truncated = _scan_iac_candidates(tree_entries, path)
    return candidates, excluded


def _ledger_reports_truncation(ledger: Sequence[Any]) -> bool:
    """Did the fetch seam tell us the candidate list was cut at the cap?"""
    return any(
        TRUNCATION_LEDGER_REASON in str(item.get("reason") or "")
        for item in ledger or ()
        if isinstance(item, dict)
    )


# ---------------------------------------------------------------------------
# Declaration parsing (PURE, regex-based on comment-stripped HCL)
# ---------------------------------------------------------------------------

#: Comment removal is LINE-oriented and blunt: it does not know about quotes,
#: so a ``#`` inside a string literal would truncate the rest of that line.
#: Acceptable trade - the only constructs this parser cares about
#: (``required_version``/``required_providers``) are structural lines that never
#: embed hashes, and a false positive here costs one parse warning, never a
#: fabricated version.
_TRAILING_HASH_COMMENT = re.compile(r"(?m)#.*$")
_TRAILING_SLASH_COMMENT = re.compile(r"(?m)//.*$")

_REQUIRED_VERSION = re.compile(r"""\brequired_version\s*=\s*(['"])(?P<value>[^'"]+)\1""")
_PROVIDERS_KEYWORD = re.compile(r"\brequired_providers\b\s*\{")
_PROVIDER_ENTRY_OBJECT = re.compile(
    r"(?P<name>[A-Za-z0-9_-]+)\s*=\s*\{(?P<body>[^{}]*)\}", re.DOTALL
)
_PROVIDER_ENTRY_SHORTHAND = re.compile(
    r"""(?P<name>[A-Za-z0-9_-]+)\s*=\s*(?P<quote>['"])(?P<value>[^'"]*)(?P=quote)"""
)
_SOURCE_ASSIGNMENT = re.compile(r"""\bsource\s*=\s*(['"])(?P<value>[^'"]+)\1""")
_VERSION_ASSIGNMENT = re.compile(r"""\bversion\s*=\s*(['"])(?P<value>[^'"]+)\1""")
_ANY_ASSIGNMENT = re.compile(r"(?P<name>[A-Za-z0-9_-]+)\s*=")


def _strip_comments(text: str) -> str:
    return _TRAILING_SLASH_COMMENT.sub("", _TRAILING_HASH_COMMENT.sub("", str(text or "")))


def _balanced_block(text: str, brace_index: int) -> Optional[str]:
    """Contents of the ``{`` at ``brace_index`` through its matching close.

    Quote-aware: a brace inside a string literal must not close the block.
    Returns ``None`` when the block is unterminated (truncated paste, hostile
    input) - the caller warns rather than guesses.
    """
    depth = 0
    quote = ""
    for index in range(brace_index, len(text)):
        char = text[index]
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[brace_index + 1 : index]
    return None


def _infer_source(name: str) -> str:
    """Registry shorthand ``aws`` really means ``hashicorp/aws``."""
    return f"hashicorp/{str(name or '').strip().lower()}"


def _merge_provider(
    providers: Dict[str, Dict[str, Any]], entry: Dict[str, Any], fname: str
) -> None:
    """Record one parsed provider declaration, first spelling wins.

    Duplicate declarations across files are a REAL smell, but resolving them by
    "later file overrides earlier" would make the verdict depend on dict order;
    deterministically keeping the first (filenames visited sorted) keeps two
    runs of the same tree byte-comparable.
    """
    name = str(entry.get("name") or "").strip().lower()
    if not name or name in providers:
        return
    providers[name] = {
        "name": name,
        "source": str(entry.get("source") or ""),
        "versionConstraint": entry.get("versionConstraint"),
        "sourceInferred": bool(entry.get("sourceInferred")),
    }


def parse_provider_requirements(sources: Dict[str, str]) -> Dict[str, Any]:
    """Extract ``required_version`` + ``required_providers`` from HCL text.

    Args:
        sources: ``{filename: full file text}`` for the collected files.

    Returns:
        ``{"requiredVersion": str|None, "providers": [{name, source,
        versionConstraint, sourceInferred}], "parseWarnings": [str]}`` with
        providers sorted by name.

    WHY REGEX AND NOT A PARSER: this runs over UNTRUSTED, often BROKEN code
    that must never be allowed to fail the evaluation. A real HCL parser would
    refuse half the interesting inputs (partial migrations, templated blocks)
    and add a dependency; a tolerant scanner plus a visible warning ledger gets
    the same honesty with nothing to install. Malformed blocks are skipped
    SILENTLY as verdicts but COUNTED as warnings, so "we could not read this"
    is never mistaken for "this is fine".
    """
    required_version: Optional[str] = None
    parse_warnings: List[str] = []
    providers: Dict[str, Dict[str, Any]] = {}

    for fname in sorted(sources or {}):
        text = _strip_comments(sources.get(fname) or "")
        if not text.strip():
            continue

        if required_version is None:
            version_match = _REQUIRED_VERSION.search(text)
            if version_match:
                required_version = version_match.group("value").strip()

        keyword = _PROVIDERS_KEYWORD.search(text)
        if keyword is None:
            continue
        brace_index = text.find("{", keyword.end() - 1)
        body = _balanced_block(text, brace_index) if brace_index >= 0 else None
        if body is None:
            parse_warnings.append(
                f"'required_providers' block in {fname} is not terminated; skipped"
            )
            continue

        consumed: List[Tuple[int, int]] = []
        for match in _PROVIDER_ENTRY_OBJECT.finditer(body):
            inner = match.group("body")
            source_match = _SOURCE_ASSIGNMENT.search(inner)
            version_match = _VERSION_ASSIGNMENT.search(inner)
            source = source_match.group("value").strip() if source_match else ""
            if not source:
                parse_warnings.append(
                    f"required_providers entry '{match.group('name')}' in {fname} "
                    "declares no source; assuming the default registry namespace"
                )
                source = _infer_source(match.group("name"))
            _merge_provider(
                providers,
                {
                    "name": match.group("name"),
                    "source": source,
                    "versionConstraint": version_match.group("value").strip()
                    if version_match
                    else None,
                    "sourceInferred": False,
                },
                fname,
            )
            consumed.append(match.span())

        for match in _PROVIDER_ENTRY_SHORTHAND.finditer(body):
            if any(start <= match.start() < end for start, end in consumed):
                continue  # already handled as an object-form entry
            value = match.group("value").strip()
            if "/" in value and " " not in value:
                # Registry address shorthand: `aws = "registry/ns/name"`.
                _merge_provider(
                    providers,
                    {"name": match.group("name"), "source": value,
                     "versionConstraint": None, "sourceInferred": False},
                    fname,
                )
            else:
                _merge_provider(
                    providers,
                    {"name": match.group("name"), "source": _infer_source(match.group("name")),
                     "versionConstraint": value or None, "sourceInferred": True},
                    fname,
                )
            consumed.append(match.span())

        # Anything left assigning inside the block is syntax this scanner does
        # not model (locals, nested aliases). Name it rather than swallow it.
        for match in _ANY_ASSIGNMENT.finditer(body):
            if any(start <= match.start() < end for start, end in consumed):
                continue
            snippet = body[max(0, match.start() - 20) : match.end() + 20].strip()
            parse_warnings.append(
                f"ignoring unparsable required_providers content in {fname}: {snippet!r}"
            )

    return {
        "requiredVersion": required_version,
        "providers": [providers[name] for name in sorted(providers)],
        "parseWarnings": parse_warnings,
    }


# ---------------------------------------------------------------------------
# Version-floor heuristic (PURE)
# ---------------------------------------------------------------------------

# Longest operators first: `>=` must win over `>`, `~>` over `~`, `!=` over `!`.
_CONSTRAINT_CLAUSE = re.compile(
    r"^\s*(?P<op>>=|<=|~=|~>|!=|>|<|=)?\s*(?P<number>\d+(?:\.\d+)*)"
)

#: Operators that constrain UPWARDS or EXCLUDE; none of them establishes a floor.
_UPPER_BOUND_OPERATORS = frozenset({"<", "<=", "!="})


def _constraint_floor(constraint: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """Lowest version a constraint permits, as a ``(major, minor, patch)`` triple.

    ``~> 5.0`` -> ``(5, 0, 0)``; ``">= 5.0, < 6.0"`` -> ``(5, 0, 0)``; a lone
    ``!= 5.1.0`` -> ``None`` (an exclusion proves nothing about the floor);
    unparsable or absent -> ``None``.

    BLIND SPOTS, STATED PLAINLY (this is a comparator aid, not a solver):

    * Pre-release and build metadata (``1.5.0-beta1``, ``+metadata``) are
      discarded, so ``>= 1.5.0-beta1`` compares as ``1.5.0``.
    * ``~>`` (pessimistic) is honoured as a bare floor; its implicit UPPER bound
      is ignored, so ``~> 5.0`` and ``>= 5.0`` score identically.
    * Wildcards (``1.5.*``) collapse to their numeric prefix.
    * Clauses are AND-ed, and the floor is the MINIMUM of the lower-bound
      clauses - correct for conjunctions, useless for unions.
    * Prereleases are excluded by Terraform/OpenTofu semantics unless explicitly
      requested; that nuance is not modelled.

    Anything ambiguous yields ``None`` and the caller reports ``unknown`` rather
    than inventing a verdict.
    """
    text = str(constraint or "").strip()
    if not text:
        return None
    floors: List[Tuple[int, int, int]] = []
    for clause in text.split(","):
        chunk = clause.strip()
        if not chunk:
            continue
        match = _CONSTRAINT_CLAUSE.match(chunk)
        if match is None:
            continue
        operator = match.group("op") or "="
        if operator in _UPPER_BOUND_OPERATORS:
            continue
        digits = match.group("number").split(".")
        while len(digits) < 3:
            digits.append("0")
        floors.append(tuple(int(part) for part in digits[:3]))  # type: ignore[arg-type]
    if not floors:
        return None
    return min(floors)


# ---------------------------------------------------------------------------
# Provider-version mismatch assessment (PURE - the report's headline)
# ---------------------------------------------------------------------------

TOFU_VERDICT_COMPATIBLE = "compatible"
TOFU_VERDICT_MISMATCH = "mismatch"
TOFU_VERDICT_UNKNOWN = "unknown"

PROVIDER_VERDICT_COMPATIBLE = "compatible"
PROVIDER_VERDICT_OUTDATED = "outdated"
PROVIDER_VERDICT_UNPINNED = "unpinned"
PROVIDER_VERDICT_UNKNOWN_SOURCE = "unknown_source"

OVERALL_ALIGNED = "aligned"
OVERALL_WARNINGS = "warnings"
OVERALL_MISMATCHES = "mismatches"


def _judge_tofu(
    required: Optional[str],
    *,
    platform_version: str,
    platform_triple: Optional[Tuple[int, int, int]],
    required_triple: Optional[Tuple[int, int, int]],
    floor_triple: Optional[Tuple[int, int, int]],
) -> Tuple[str, str]:
    """Can the platform's OpenTofu honour what the repo asked for?

    The rule collapses to something defensible: the platform version must sit at
    or above BOTH the repo's stated floor AND the platform's own
    import-blocks floor (:data:`PLATFORM_TOFU_FLOOR`). Anything unparsable is
    ``unknown`` - never a silent pass.
    """
    floor_label = ".".join(str(part) for part in (floor_triple or (1, 7, 0)))
    if not required:
        if platform_triple is None:
            return TOFU_VERDICT_UNKNOWN, (
                "The repository declares no required_version and the platform "
                "OpenTofu version could not be determined; assume the runner "
                "image default and re-check after upgrading."
            )
        if floor_triple is not None and platform_triple < floor_triple:
            return TOFU_VERDICT_MISMATCH, (
                f"No required_version is declared and the platform evaluates "
                f"with OpenTofu {platform_version}, below the import-blocks "
                f"era floor ({floor_label}); declare required_version and ask "
                "for a newer runner image before adopting."
            )
        return TOFU_VERDICT_COMPATIBLE, (
            f"No required_version is declared; the platform's OpenTofu "
            f"{platform_version} satisfies the import-blocks era floor "
            f"({floor_label}). Pin required_version so future runners stay "
            "predictable."
        )

    if required_triple is None:
        return TOFU_VERDICT_UNKNOWN, (
            f"The repository requires OpenTofu '{required}', which could not be "
            "interpreted as a version constraint; review the terraform "
            "required_version block by hand."
        )
    if platform_triple is None:
        return TOFU_VERDICT_UNKNOWN, (
            f"The repository requires OpenTofu '{required}' but the platform "
            "version could not be determined; the comparison is unverifiable."
        )
    if platform_triple < required_triple:
        return TOFU_VERDICT_MISMATCH, (
            f"The repository requires OpenTofu '{required}' but the platform "
            f"evaluates with {platform_version}; relax the requirement or ask "
            "for a newer runner image before adopting."
        )
    if floor_triple is not None and platform_triple < floor_triple:
        return TOFU_VERDICT_MISMATCH, (
            f"The repository requires OpenTofu '{required}' and the platform "
            f"evaluates with {platform_version}, below the import-blocks era "
            f"floor ({floor_label}); declare a floor of {floor_label} or higher."
        )
    return TOFU_VERDICT_COMPATIBLE, (
        f"The repository requires OpenTofu '{required}' and the platform "
        f"evaluates with {platform_version}, which satisfies it."
    )


def _judge_provider(
    provider: Dict[str, Any], baseline: Dict[str, str]
) -> Dict[str, Any]:
    """Compare ONE declared provider against the platform baseline."""
    name = str(provider.get("name") or "")
    source = str(provider.get("source") or "")
    constraint = provider.get("versionConstraint")
    baseline_constraint = baseline.get(source)
    assessed: Dict[str, Any] = {
        "name": name,
        "source": source,
        "versionConstraint": constraint,
        "baselineFloor": baseline_constraint,
        "verdict": PROVIDER_VERDICT_COMPATIBLE,
        "advice": "",
        "sourceInferred": bool(provider.get("sourceInferred")),
    }
    if baseline_constraint is None:
        # No opinion held => say so. Guessing a baseline would manufacture
        # authority this platform does not have.
        assessed["verdict"] = PROVIDER_VERDICT_UNKNOWN_SOURCE
        assessed["advice"] = f"no platform baseline for '{source}'; review manually"
        return assessed
    baseline_floor = _constraint_floor(baseline_constraint)
    declared_floor = _constraint_floor(constraint)
    if constraint is None:
        assessed["verdict"] = PROVIDER_VERDICT_UNPINNED
        assessed["advice"] = (
            f"provider '{name}' declares no version constraint; pin it "
            f"(baseline '{baseline_constraint}') so a runner upgrade cannot "
            "silently change behaviour"
        )
        return assessed
    if declared_floor is None:
        # Present but unintelligible: reporting "unpinned" would be a lie, so
        # the verdict stays in the closed vocabulary while the ADVICE tells the
        # truth about what actually happened.
        assessed["verdict"] = PROVIDER_VERDICT_UNPINNED
        assessed["advice"] = (
            f"provider '{name}' pins '{constraint}', which could not be read "
            f"as a version floor (baseline '{baseline_constraint}'); rewrite "
            "the constraint as a plain comparison"
        )
        return assessed
    if baseline_floor is not None and declared_floor < baseline_floor:
        assessed["verdict"] = PROVIDER_VERDICT_OUTDATED
        assessed["advice"] = (
            f"provider '{name}' allows '{constraint}', below the platform "
            f"baseline '{baseline_constraint}'; raise the constraint before "
            "adopting so regenerated code and existing code agree"
        )
        return assessed
    assessed["advice"] = (
        f"provider '{name}' constraint '{constraint}' meets the platform "
        f"baseline '{baseline_constraint}'."
    )
    return assessed


def assess_provider_report(
    parsed: Dict[str, Any],
    *,
    platform_tofu_version: str,
    provider_baseline: Optional[Dict[str, str]] = None,
    tofu_floor: str = PLATFORM_TOFU_FLOOR,
) -> Dict[str, Any]:
    """Build the ``providerReport`` section: what the code wants vs what we ship.

    Args:
        parsed: output of :func:`parse_provider_requirements`.
        platform_tofu_version: the OpenTofu the runner image actually carries.
        provider_baseline: source -> minimum constraint (defaults to
            :data:`PROVIDER_BASELINE`).
        tofu_floor: earliest OpenTofu that can express import blocks.

    Returns:
        ``{tofu, providers, parseWarnings, overallVerdict, summary}``.
        ``overallVerdict`` precedence is ``mismatches`` > ``warnings`` >
        ``aligned``: a genuinely conflicting constraint outranks an unpinned one,
        and an unpinned one outranks silence.
    """
    baseline = dict(PROVIDER_BASELINE if provider_baseline is None else provider_baseline)
    parsed = parsed if isinstance(parsed, dict) else {}
    platform_version = str(platform_tofu_version or "").strip() or DEFAULT_PLATFORM_TOFU_VERSION

    required = parsed.get("requiredVersion")
    required_text = str(required).strip() if required else None
    tofu_verdict, tofu_advice = _judge_tofu(
        required_text,
        platform_version=platform_version,
        platform_triple=_constraint_floor(platform_version),
        required_triple=_constraint_floor(required_text),
        floor_triple=_constraint_floor(tofu_floor),
    )
    tofu_section = {
        "requiredVersion": required_text,
        "platformVersion": platform_version,
        "floor": tofu_floor,
        "verdict": tofu_verdict,
        "advice": tofu_advice,
    }

    providers = [
        _judge_provider(entry, baseline)
        for entry in (parsed.get("providers") or [])
        if isinstance(entry, dict)
    ]
    warnings = [str(warning) for warning in (parsed.get("parseWarnings") or [])]

    blocking: List[Dict[str, Any]] = []
    cautionary: List[Dict[str, Any]] = []
    if tofu_verdict == TOFU_VERDICT_MISMATCH:
        blocking.append({"label": "OpenTofu", "advice": tofu_advice})
    elif tofu_verdict == TOFU_VERDICT_UNKNOWN:
        cautionary.append({"label": "OpenTofu", "advice": tofu_advice})
    for provider in providers:
        verdict = provider.get("verdict")
        if verdict == PROVIDER_VERDICT_OUTDATED:
            blocking.append({"label": provider.get("name"), "advice": provider.get("advice")})
        elif verdict in (PROVIDER_VERDICT_UNPINNED, PROVIDER_VERDICT_UNKNOWN_SOURCE):
            cautionary.append({"label": provider.get("name"), "advice": provider.get("advice")})

    if blocking:
        overall = OVERALL_MISMATCHES
        summary = str(blocking[0].get("advice") or "")
    elif cautionary:
        overall = OVERALL_WARNINGS
        summary = str(cautionary[0].get("advice") or "")
    else:
        overall = OVERALL_ALIGNED
        summary = (
            "Nothing conflicts: the brought-in code agrees with the platform's "
            f"OpenTofu {platform_version} and every known provider baseline."
        )

    return {
        "tofu": tofu_section,
        "providers": providers,
        "parseWarnings": warnings,
        "overallVerdict": overall,
        "summary": summary,
    }


def assemble_report(
    *,
    evaluation_id: str,
    repo: str,
    branch: str,
    path: str,
    collected: List[Dict[str, Any]],
    provider_report: Dict[str, Any],
    sandbox_section: Dict[str, Any],
    import_offer: Dict[str, Any],
    collection_ledger: Optional[List[Dict[str, Any]]] = None,
    truncated: bool = False,
) -> Dict[str, Any]:
    """Merge every section into the persisted report shape (``schemaVersion: 1``).

    Pure assembly: no I/O, no defaults invented here. ``generatedAt`` is a NAIVE
    UTC ISO string because every TIMESTAMP in this lineage is naive - mixing
    offsets into stored JSON would make two reports incomparable at a glance.
    """
    return {
        "schemaVersion": REPORT_SCHEMA_VERSION,
        "evaluationId": evaluation_id,
        "repo": repo,
        "branch": branch,
        "path": path,
        "collectedFiles": list(collected or []),
        "collectionLedger": list(collection_ledger or []),
        "truncated": bool(truncated),
        "providerReport": provider_report if isinstance(provider_report, dict) else {},
        "sandbox": sandbox_section if isinstance(sandbox_section, dict) else {},
        "importOffer": import_offer if isinstance(import_offer, dict) else {},
        "generatedAt": _naive_utc_now().replace(microsecond=0).isoformat(),
    }


# ---------------------------------------------------------------------------
# Seam: collecting the files from the forge
# ---------------------------------------------------------------------------


async def default_fetcher(
    repo: str, branch: str, path: str
) -> Tuple[Dict[str, bytes], List[Dict[str, str]]]:
    """Fetch every candidate IaC file at ``repo@branch`` under ``path``.

    Returns ``(files, ledger)`` where ``files`` maps the REPO-RELATIVE path to
    raw bytes and ``ledger`` is the ``{path, reason}`` list of everything that
    was NOT taken (rule exclusions, unreadable files, oversize files, budget
    exhaustion, selection truncation). The ledger is not decoration: it is the
    disclosure that makes the eventual verdict interpretable.

    Raises :class:`RepoAdoptError` when the forge is unconfigured, the tree is
    unreadable, or nothing under ``path`` qualifies as IaC - a sandbox built
    from an empty directory would "validate" successfully and mean nothing.
    """
    if not _gitea.configured():
        raise RepoAdoptError(
            "Gitea is not configured (GITEA_URL/GITEA_TOKEN) - cannot fetch "
            f"'{path}' from {repo}@{branch}; configure the forge before requesting "
            "a code adoption"
        )

    tree = await _gitea.fetch_tree(repo, branch)
    if tree is None:
        raise RepoAdoptError(
            f"Gitea returned no tree for {repo}@{branch} (missing repo/ref, or "
            "the forge refused the read); nothing was evaluated"
        )

    candidates, excluded, truncated = _scan_iac_candidates(tree, path)
    if not candidates:
        raise RepoAdoptError(
            f"no .tf/.tofu files found under '{path}' at {repo}@{branch}"
        )

    ledger: List[Dict[str, str]] = list(excluded)
    if truncated:
        ledger.append(
            {
                "path": "*",
                "reason": (
                    f"{TRUNCATION_LEDGER_REASON}: more than {MAX_FILES} IaC "
                    f"candidates live under '{path}'; only the first "
                    f"{MAX_FILES} alphabetically were evaluated"
                ),
            }
        )

    files: Dict[str, bytes] = {}
    total_bytes = 0
    for entry in candidates:
        entry_path = str(entry.get("path") or "")
        content = await _gitea.fetch_raw(repo, branch, entry_path)
        if content is None:
            # A vanished file is a fact worth recording, not a reason to abort:
            # the rest of the tree still tells a coherent story.
            ledger.append({"path": entry_path, "reason": "fetch-failed"})
            continue
        payload = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        if len(payload) > MAX_PER_FILE_BYTES:
            ledger.append({"path": entry_path, "reason": "oversize"})
            continue
        if total_bytes + len(payload) > MAX_TOTAL_BYTES:
            ledger.append({"path": entry_path, "reason": "budget"})
            continue
        files[entry_path] = payload
        total_bytes += len(payload)

    if not files:
        raise RepoAdoptError(
            f"every IaC candidate under '{path}' at {repo}@{branch} was "
            "unreadable or over budget; nothing was evaluated"
        )
    return files, ledger


def _workspace_target(workspace: Path, relative: str) -> Path:
    """Resolve one repo path INSIDE the workspace, refusing every escape hatch.

    Defence in depth: reject absolute paths, reject any ``..`` segment, reject
    characters outside :data:`_UNSAFE_PATH_CHARACTER`, and FINALLY verify the
    resolved target is still underneath the workspace. The forge is untrusted
    input; the container mounts whatever we write here.
    """
    raw = str(relative or "").strip()
    if not raw or raw.startswith("/"):
        raise RepoAdoptError(
            f"refusing to materialise '{relative}' outside the evaluation workspace"
        )
    segments = [seg for seg in raw.replace("\\", "/").split("/") if seg not in ("", ".")]
    if not segments:
        raise RepoAdoptError(f"'{relative}' does not name a file inside the workspace")
    for segment in segments:
        if segment == "..":
            raise RepoAdoptError(
                f"path '{relative}' climbs out of the evaluation workspace; refused"
            )
        if _UNSAFE_PATH_CHARACTER.search(segment):
            raise RepoAdoptError(
                f"'{segment}' contains characters that cannot be trusted as a "
                "workspace path component"
            )
    target = workspace.joinpath(*segments)
    try:
        target.resolve().relative_to(workspace.resolve())
    except (ValueError, OSError) as exc:
        raise RepoAdoptError(f"'{relative}' resolves outside the workspace; refused") from exc
    return target


def prepare_workspace(root: Path, evaluation_id: str, files: Dict[str, bytes]) -> Path:
    """Create ``root/<evaluation>/run-<uuid12>/workspace`` and populate it.

    Fresh uuid subdirectory per run (the F6.3 rule): two evaluations of one
    row never scribble over each other, and the retention sweeper can age whole
    runs independently.
    """
    safe_evaluation = _safe_directory_component(evaluation_id)
    run_id = uuid.uuid4().hex[:12]
    workspace = root / safe_evaluation / f"run-{run_id}" / "workspace"
    workspace.mkdir(parents=True, exist_ok=False)
    for relative, payload in sorted(files.items()):
        target = _workspace_target(workspace, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    return workspace


# ---------------------------------------------------------------------------
# Seam: driving the sandbox legs (docker, argv-only, no credentials forwarded)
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


async def _spawn(argv: List[str], *, timeout_seconds: Optional[int] = None) -> Any:
    """create_subprocess_exec with a hard timer that abandons the child.

    Local twin of services.import_generate._spawn: importing a sibling
    feature's private helper would couple two independent subprocess contracts
    together for no gain.
    """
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
        raise TimeoutError(
            f"sandbox leg exceeded {timeout_seconds}s and was abandoned "
            f"(argv[0]={argv[0]!r}); check for orphaned containers"
        ) from exc


def _tail(text: Any) -> str:
    return str(text or "")[-TAIL_CHARACTERS:]


_PLAN_SUMMARY_LINE = re.compile(r"^(Plan:.*)$", re.MULTILINE)


def _plan_summary(*outputs: str) -> Optional[str]:
    """Pull the ``Plan: N to add, ...`` line out of tofu's own words."""
    for output in outputs:
        match = _PLAN_SUMMARY_LINE.search(str(output or ""))
        if match:
            return match.group(1).strip()
    return None


def _looks_like_credential_failure(combined: str) -> bool:
    lowered = str(combined or "").lower()
    return any(marker in lowered for marker in AUTH_FAILURE_MARKERS)


def _leg_result(**overrides: Any) -> Dict[str, Any]:
    leg: Dict[str, Any] = {
        "ran": False,
        "exitCode": None,
        "stdoutTail": "",
        "stderrTail": "",
        "status": LEG_SKIPPED,
        "durationSeconds": 0.0,
    }
    leg.update(overrides)
    return leg


async def _run_leg(
    binary: str,
    image: str,
    workspace: Path,
    tofu_args: Sequence[str],
    *,
    timeout_seconds: int,
    auth_sensitive: bool = False,
) -> Dict[str, Any]:
    """ONE docker leg: mount the workspace rw, run tofu, classify the outcome.

    The workspace is mounted READ-WRITE because ``tofu init`` must write
    ``.terraform/``; nothing else about the invocation grants power - there is
    no ``-e`` flag, no env file and no credential of any kind in sight.
    """
    argv = [
        binary, "run", "--rm",
        "-v", f"{workspace}:/workspace",
        "-w", "/workspace",
        image,
        *[str(arg) for arg in tofu_args],
    ]
    started = time.monotonic()
    try:
        proc = await _spawn(argv, timeout_seconds=timeout_seconds)
    except TimeoutError as exc:
        raise RepoAdoptError(str(exc)) from exc
    stdout_tail = await _read_limited(proc.stdout)
    stderr_tail = await _read_limited(proc.stderr)
    await proc.wait()
    exit_code = int(proc.returncode or 0)
    if exit_code == 0:
        status = LEG_OK
    elif auth_sensitive and _looks_like_credential_failure(f"{stdout_tail}\n{stderr_tail}"):
        # Distinct from "failed" on purpose: the CODE is fine, the platform
        # merely has no credentials to plan against. Different remedy, so a
        # different word.
        status = LEG_BLOCKED_CREDENTIALS
    else:
        status = LEG_FAILED
    return _leg_result(
        ran=True,
        exitCode=exit_code,
        stdoutTail=_tail(stdout_tail),
        stderrTail=_tail(stderr_tail),
        status=status,
        durationSeconds=round(time.monotonic() - started, 3),
    )


def _sandbox_verdict(init: Dict[str, Any], validate: Dict[str, Any], plan: Dict[str, Any]) -> str:
    """Fold three leg outcomes into ONE headline verdict."""
    if init.get("status") != LEG_OK:
        return SANDBOX_VERDICT_INIT_FAILED
    if validate.get("status") != LEG_OK:
        return SANDBOX_VERDICT_INVALID_CONFIG
    if plan.get("status") == LEG_OK:
        return SANDBOX_VERDICT_VALID_AND_PLANNED
    if plan.get("status") == LEG_BLOCKED_CREDENTIALS:
        return SANDBOX_VERDICT_NEEDS_CREDENTIALS
    return SANDBOX_VERDICT_INVALID_PLAN


async def default_sandbox_runner(
    workspace: Path,
    *,
    image: Optional[str] = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Run ``tofu init`` -> ``validate`` -> ``plan`` inside the pinned image.

    Three SEQUENTIAL argv-only legs; each depends on its predecessor, so a leg
    whose predecessor failed is reported ``ran=False, status='skipped'`` rather
    than pretended-ok. There is NO apply verb anywhere in this module and no
    credential is forwarded into the container - a plan against no state is the
    most this path can honestly promise.

    Raises :class:`RepoAdoptError` when docker or the image is missing, or when
    a leg exceeds its timeout (never fake a verdict).
    """
    binary = _docker_binary()
    if binary is None:
        raise RepoAdoptError(
            "docker CLI not found - cannot run the adoption sandbox (set DOCKER_BIN "
            "or install a container runtime on the backend host)"
        )
    chosen_image = image or sandbox_image()

    # Cheap image probe: a mistyped tag should surface as a legible error here,
    # not as an ambiguous pull failure from a container that never starts.
    probe = await _spawn([binary, "image", "inspect", chosen_image])
    if probe.returncode != 0:
        raise RepoAdoptError(
            f"sandbox image '{chosen_image}' is not present locally "
            f"(docker image inspect rc={probe.returncode}); build/pull it first"
        )

    init = await _run_leg(
        binary, chosen_image, workspace,
        ("tofu", "init", "-backend=false", "-input=false", "-no-color"),
        timeout_seconds=timeout_seconds,
    )
    validate = _leg_result()
    plan = _leg_result(planSummary=None)
    if init.get("status") == LEG_OK:
        validate = await _run_leg(
            binary, chosen_image, workspace,
            ("tofu", "validate", "-no-color"),
            timeout_seconds=timeout_seconds,
        )
        if validate.get("status") == LEG_OK:
            plan = await _run_leg(
                binary, chosen_image, workspace,
                ("tofu", "plan", "-input=false", "-no-color"),
                timeout_seconds=timeout_seconds,
                auth_sensitive=True,
            )
            plan["planSummary"] = (
                _plan_summary(plan.get("stdoutTail"), plan.get("stderrTail"))
                if plan.get("status") == LEG_OK
                else None
            )

    return {
        "image": chosen_image,
        "verdict": _sandbox_verdict(init, validate, plan),
        "init": init,
        "validate": validate,
        "plan": plan,
    }


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _fetch_evaluation(adapter: Any, evaluation_id: str) -> Dict[str, Any]:
    rows = _rows(await _query(adapter, _SELECT_BY_ID_SQL, {"id": evaluation_id}))
    if not rows:
        raise EvaluationNotFound(f"No repo-adoption evaluation with id '{evaluation_id}'.")
    return _row_map(rows[0], _EVAL_COLUMNS)


async def _mark_evaluating(adapter: Any, evaluation_id: str) -> None:
    await _query(
        adapter,
        _MARK_EVALUATING_SQL,
        {"id": evaluation_id, "status": STATUS_EVALUATING, "updated_at": _naive_utc_now()},
        write=True,
    )


async def _mark_evaluated(
    adapter: Any,
    evaluation_id: str,
    collected: List[Dict[str, Any]],
    report: Dict[str, Any],
) -> None:
    await _query(
        adapter,
        _MARK_EVALUATED_SQL,
        {
            "id": evaluation_id,
            "status": STATUS_EVALUATED,
            "files_collected": _dump_json(collected),
            "report_json": _dump_json(report),
            "updated_at": _naive_utc_now(),
        },
        write=True,
    )


async def _mark_failed(adapter: Any, evaluation_id: str, error_message: str) -> None:
    await _query(
        adapter,
        _MARK_FAILED_SQL,
        {
            "id": evaluation_id,
            "status": STATUS_FAILED,
            "errors": _dump_json([{"phase": "evaluate", "error": error_message}]),
            "updated_at": _naive_utc_now(),
        },
        write=True,
    )


async def compute_import_offer(
    adapter: Any,
    *,
    project_id: Any,
    cloud_account_ref: Any,
    region: Any,
) -> Dict[str, Any]:
    """Would generating import blocks for this project actually help?

    The offer is conditional on COORDINATES the operator supplied: without
    ``cloud_account_ref`` + ``region`` there is nothing to correlate live
    resources against, and answering "eligible" anyway would invite a generation
    run with no targets. Database trouble here must NOT sink the evaluation -
    the code analysis is valuable on its own - so probe failures degrade to an
    ineligible offer that SAYS it degraded.
    """
    reference = str(cloud_account_ref or "").strip()
    region_value = str(region or "").strip()
    if not reference or not region_value:
        return {
            "eligible": False,
            "reasons": [IMPORT_OFFER_NO_COORDINATES],
            "candidateSessions": [],
            "hint": None,
        }

    try:
        rows = _rows(
            await _query(
                adapter,
                _SELECT_IMPORT_CANDIDATES_SQL,
                {"pid": str(project_id or "")},
            )
        )
    except Exception as exc:  # noqa: BLE001 - an offer probe never sinks a run
        logger.warning("repo adoption: import-offer probe failed: %s", exc)
        return {
            "eligible": False,
            "reasons": [f"import-offer probe failed: {exc}"],
            "candidateSessions": [],
            "hint": None,
        }

    candidates = [
        {
            "sessionId": record.get("id"),
            "region": record.get("region"),
            "status": record.get("status"),
            "totalResources": int(record.get("total_resources") or 0),
        }
        for record in (
            _row_map(row, ("id", "region", "status", "total_resources")) for row in rows
        )
    ]
    if not candidates:
        return {
            "eligible": False,
            "reasons": [IMPORT_OFFER_NO_SCANS],
            "candidateSessions": [],
            "hint": None,
        }
    return {
        "eligible": True,
        "reasons": [f"{len(candidates)} live-resource scan(s) exist for this project"],
        "candidateSessions": candidates,
        "hint": IMPORT_OFFER_HINT,
    }


async def run_evaluation(
    adapter: Any,
    evaluation_id: str,
    *,
    fetcher: Optional[Any] = None,
    sandbox_runner: Optional[Any] = None,
    root: Optional[Path] = None,
    image: Optional[str] = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Evaluate one adoption row, start to finish. Returns the report + status.

    Posture mirrors :func:`services.import_generate.run_generate`: the row is
    claimed (``evaluating``) BEFORE any external work, and EVERYTHING after that
    claim is wrapped so any fault - forge, docker, disk, unforeseen - lands the
    row in ``failed`` with a self-explaining ``errors`` ledger and then
    re-raises. The pre-claim guards (unknown id, wrong status) deliberately
    escape unwrapped: painting a healthy row ``failed`` because somebody asked
    about the wrong lifecycle moment would be its own kind of lie.
    """
    row = await _fetch_evaluation(adapter, evaluation_id)
    status = str(row.get("status") or "")
    if status not in (STATUS_PENDING, STATUS_EVALUATING):
        raise EvaluationNotPending(
            f"Evaluation '{evaluation_id}' is '{status or 'unknown'}'; only "
            "'pending' or 'evaluating' rows can be (re-)evaluated.",
            http_status=409,
        )

    await _mark_evaluating(adapter, evaluation_id)

    try:
        root_dir = Path(root) if root is not None else adoption_root()
        try:
            prune_old_runs(root_dir, retention_hours=retention_hours())
        except Exception as exc:  # noqa: BLE001 - hygiene never sinks the ship
            logger.warning("repo adoption: prune failed for %s: %s", root_dir, exc)

        repo = str(row.get("repo") or "")
        branch = str(row.get("branch") or "")
        path = str(row.get("path") or ".")

        fetch = fetcher if fetcher is not None else default_fetcher
        files, ledger = await fetch(repo, branch, path)

        workspace = prepare_workspace(root_dir, evaluation_id, files)

        sources = {
            name: payload.decode("utf-8", errors="replace") for name, payload in files.items()
        }
        parsed = parse_provider_requirements(sources)
        provider_report = assess_provider_report(
            parsed,
            platform_tofu_version=(
                os.getenv("IACGENIE_TOFU_VERSION", "").strip() or DEFAULT_PLATFORM_TOFU_VERSION
            ),
        )

        runner = sandbox_runner if sandbox_runner is not None else default_sandbox_runner
        sandbox = await runner(workspace, image=image, timeout_seconds=timeout_seconds)

        import_offer = await compute_import_offer(
            adapter,
            project_id=row.get("project_id"),
            cloud_account_ref=row.get("cloud_account_ref"),
            region=row.get("region"),
        )

        collected = sorted(
            (
                {"path": name, "bytes": len(payload), "sha256": _sha256(payload)}
                for name, payload in files.items()
            ),
            key=lambda item: str(item["path"]),
        )
        report = assemble_report(
            evaluation_id=evaluation_id,
            repo=repo,
            branch=branch,
            path=path,
            collected=collected,
            provider_report=provider_report,
            sandbox_section=sandbox,
            import_offer=import_offer,
            collection_ledger=list(ledger or []),
            truncated=_ledger_reports_truncation(ledger),
        )

        await _mark_evaluated(adapter, evaluation_id, collected, report)
    except Exception as exc:  # noqa: BLE001 - contained body, always
        logger.error("repo adoption evaluation failed for %s: %s", evaluation_id, exc)
        await _mark_failed(adapter, evaluation_id, str(exc))
        raise

    return {**report, "status": STATUS_EVALUATED}


async def record_decision(
    adapter: Any,
    evaluation_id: str,
    decision: str,
    *,
    actor: str,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """Stamp the human's adopt-as-is / regenerate choice onto the row.

    Immutability is enforced HERE, not merely hoped for: a decision column that
    can be rewritten quietly destroys the audit trail this whole feature exists
    to produce. Requires a COMPLETED evaluation - deciding before seeing the
    report is not a decision, it is a guess with a signature on it.

    Returns the refreshed row mapping (snake_case columns, ready for the
    router's camelCase projection).
    """
    choice = str(decision or "").strip()
    if choice not in DECISIONS:
        raise DecisionInvalid(
            f"decision must be one of: {', '.join(DECISIONS)}."
        )

    rows = _rows(await _query(adapter, _SELECT_DECISION_SQL, {"id": evaluation_id}))
    if not rows:
        raise EvaluationNotFound(f"No repo-adoption evaluation with id '{evaluation_id}'.")
    record = _row_map(
        rows[0], ("id", "project_id", "status", "decision", "decided_by", "decided_at", "decision_notes")
    )

    status = str(record.get("status") or "")
    if status != STATUS_EVALUATED:
        raise DecisionInvalid(
            f"decision requires a completed evaluation; status is '{status or 'unknown'}'",
            http_status=409,
        )

    existing = record.get("decision")
    if existing:
        raise DecisionInvalid(
            f"a decision was already recorded ({existing} by "
            f"{record.get('decided_by') or 'unknown'} at {record.get('decided_at') or 'unknown time'}); "
            "decisions are immutable",
            http_status=409,
        )

    stamp = _naive_utc_now()
    trimmed_notes = str(notes)[:2000] if notes else None
    await _query(
        adapter,
        _RECORD_DECISION_SQL,
        {
            "id": evaluation_id,
            "decision": choice,
            "decided_by": str(actor or ""),
            "decided_at": stamp,
            "decision_notes": trimmed_notes,
            "updated_at": stamp,
        },
        write=True,
    )

    # Built from what WE just wrote rather than re-selected: one round trip
    # instead of two, and no window in which another writer's read sees a
    # half-applied decision.
    refreshed = dict(record)
    refreshed.update(
        {
            "decision": choice,
            "decided_by": str(actor or ""),
            "decided_at": stamp,
            "decision_notes": trimmed_notes,
        }
    )
    return refreshed


# ---------------------------------------------------------------------------
# Persistence: repo_adoption_evaluations (statements cloned in family style)
# ---------------------------------------------------------------------------

_EVAL_COLUMNS = (
    "id",
    "project_id",
    "repo",
    "branch",
    "path",
    "cloud_account_ref",
    "region",
    "status",
    "files_collected",
    "report_json",
    "decision",
    "decided_by",
    "decided_at",
    "decision_notes",
    "errors",
    "created_by",
    "created_at",
    "updated_at",
)

_SELECT_BY_ID_SQL = (
    "SELECT " + ", ".join(_EVAL_COLUMNS) + " FROM repo_adoption_evaluations WHERE id = %(id)s"
)

_MARK_EVALUATING_SQL = (
    "UPDATE repo_adoption_evaluations SET status = %(status)s, updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)

_MARK_EVALUATED_SQL = (
    "UPDATE repo_adoption_evaluations SET status = %(status)s, "
    "files_collected = %(files_collected)s, report_json = %(report_json)s, "
    "updated_at = %(updated_at)s WHERE id = %(id)s"
)

_MARK_FAILED_SQL = (
    "UPDATE repo_adoption_evaluations SET status = %(status)s, errors = %(errors)s, "
    "updated_at = %(updated_at)s WHERE id = %(id)s"
)

#: Live-resource scans an import offer could point at: COMPLETED discoveries
#: (F6.1 'scanned', or F6.3's 'review_ready' successor) that actually found
#: something to import. Ordering newest-first so the FE leads with the freshest.
_SELECT_IMPORT_CANDIDATES_SQL = (
    "SELECT id, region, status, total_resources FROM import_sessions "
    "WHERE project_id = %(pid)s AND status IN ('scanned', 'review_ready') "
    "AND total_resources > 0 ORDER BY created_at DESC"
)

_SELECT_DECISION_SQL = (
    "SELECT id, project_id, status, decision, decided_by, decided_at, decision_notes "
    "FROM repo_adoption_evaluations WHERE id = %(id)s"
)

_RECORD_DECISION_SQL = (
    "UPDATE repo_adoption_evaluations SET decision = %(decision)s, "
    "decided_by = %(decided_by)s, decided_at = %(decided_at)s, "
    "decision_notes = %(decision_notes)s, updated_at = %(updated_at)s WHERE id = %(id)s"
)
