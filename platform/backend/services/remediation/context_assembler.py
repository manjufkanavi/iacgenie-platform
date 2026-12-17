# SPDX-License-Identifier: MPL-2.0
"""RAG context assembly for the guarded remediation loop (EVOLUTION-PLAN F7.3).

Step 2 of the loop is CONTEXT; step 3 (the diff) is only as trustworthy as step 2.
This module gathers eight sections - trigger, repository at HEAD, state, live
attributes, change history, policy pack, Well-Architected excerpts and prior
resolutions - and hands them to
:class:`agents.remediation_agent.RemediationDraftingAgent`.

THE ONE RULE THAT SHAPES EVERY FUNCTION BELOW
---------------------------------------------
NEVER FABRICATE A SECTION. A getter that cannot source its evidence returns
``{"available": False, "reason": "<honest cause>"}`` - not an empty placeholder,
not a guess, not a confidently-worded silence. The manifest travels with the
payload into the prompt, which tells the drafter that UNAVAILABLE means "no
evidence, do not speculate". Most of the danger in an LLM proposing infrastructure
changes is not a wrong diff; it is a fluent story about inputs that were never
supplied. Declaring the holes is what makes a proposal reviewable at all.

WHY DEGRADE INSTEAD OF RAISE
----------------------------
Five of the eight sections depend on things that routinely do not exist yet: a
checked-out repository, a resolvable ``drift_events`` row (the table itself has
existed since migration 034; the shared loader lives in
``services.remediation.drift_event_lookup`` and the CALLER supplies the event),
a live cloud refresh (F2.x/F5), a policies checkout (F7.12) and - on a fresh
database - even the ``remediation_proposals`` table this very feature creates. A getter that
raised would convert "policies repo not bootstrapped" into "no proposal at all",
which helps nobody. Every getter is therefore wrapped, and the exception TYPE and
MESSAGE come back as the reason, so an operator can tell a missing directory from
a missing table or a missing credential without reading a traceback.

WHAT IS DELIBERATELY NOT DONE HERE
----------------------------------
* No writes anywhere. Assembly is read-only, and the policy-pack section is
  read-only FOREVER: a bundle the drafter could edit would eventually be edited
  by a drafter optimising for a green pipeline (EVOLUTION-PLAN F7 research,
  "guardrail placement doctrine").
* No shell interpolation. Git is invoked with an argv list, ``shell=False`` and a
  timeout; project ids and filesystem paths never reach a command STRING.
* No clever retrieval. Keyword overlap plus pillar spread - predictable enough
  that an operator can reproduce the selection by hand when arguing with it.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from services.remediation import well_architected

logger = logging.getLogger(__name__)


#: Assembly/rendering order. FIXED so prompts (and therefore model behaviour) are
#: reproducible: moving a section changes what the model attends to first.
SECTION_ORDER: Tuple[str, ...] = (
    "trigger",
    "repo_head",
    "state_summary",
    "live_attributes",
    "change_history",
    "policy_pack",
    "well_architected",
    "past_resolutions",
)

#: Environment knobs. Each names something that may legitimately be absent.
REPO_DIR_ENV = "REMEDIATION_REPO_DIR"
POLICIES_DIR_ENV = "IACGENIE_POLICIES_DIR"
WORKSPACE_ROOT_ENV = "WORKSPACE_ROOT"

#: Where sandboxes live when ``WORKSPACE_ROOT`` is unset (generator's home turf).
DEFAULT_WORKSPACE_ROOT = "/workspace/sandboxes"

#: Repository-reading budgets. Twenty IaC-looking files is ample signal for one
#: drift fix and keeps the prompt inside a local model's comfortable context.
MAX_IAC_FILES = 20
MAX_REPO_BYTES = 200_000

#: File shapes worth reading: Terraform/OpenTofu plus Ansible playbooks. YAML is
#: admitted broadly because Kubernetes manifests and CI workflows also encode
#: desired state, and a missed file is a blind spot the agent will fill in.
IAC_SUFFIXES = (".tf", ".tfvars")
IAC_GLOBS = ("playbook*.yml", "playbook*.yaml", "*.yaml", "*.yml")

#: Never walked: version-control internals and provider caches. Both are
#: regenerable megabytes containing no authored intent.
SKIPPED_DIRECTORIES = frozenset({".git", ".terraform"})

#: Read-only git interrogation (argv lists, never a shell string).
GIT_COMMAND_TIMEOUT_SECONDS = 10.0
GIT_REV_PARSE_ARGV: Tuple[str, ...] = ("rev-parse", "HEAD")
GIT_LOG_ARGV: Tuple[str, ...] = ("log", "-5", "--pretty=%h %ad %s", "--date=short")

#: Policies checkout layout (F7.12). Capped so a pathological checkout cannot
#: balloon the prompt with thousands of rule filenames.
POLICY_RULE_SUFFIXES = (".rego", ".rules")
POLICY_VERSION_FILENAMES = ("VERSION", "version")
MAX_POLICY_FILES = 200

#: Database reads.
CHANGE_HISTORY_LIMIT = 25
PRIOR_RESOLUTION_STATUSES: Tuple[str, ...] = ("applied", "rejected", "rolled_back")
PRIOR_RESOLUTIONS_LIMIT = 5

#: Well-Architected excerpt budget (see services.remediation.well_architected).
WA_EXCERPT_LIMIT = 6

_CHANGE_HISTORY_SQL = (
    "SELECT id, user_id, action, resource_type, resource_id, created_at "
    "FROM audit_logs WHERE resource_id = %(project_id)s "
    "ORDER BY created_at DESC LIMIT %(limit)s"
)

#: Placeholders are generated from :data:`PRIOR_RESOLUTION_STATUSES` so the
#: vocabulary lives in exactly one place (the same tuple the migration CHECKs).
_PRIOR_RESOLUTIONS_SQL_TEMPLATE = (
    "SELECT id, status, title, expected_outcome, created_at FROM remediation_proposals "
    "WHERE project_id = %(project_id)s AND status IN ({placeholders}) "
    "ORDER BY created_at DESC LIMIT %(limit)s"
)

_CHANGE_HISTORY_COLUMNS = ("id", "user_id", "action", "resource_type", "resource_id", "created_at")
_PRIOR_RESOLUTION_COLUMNS = ("id", "status", "title", "expected_outcome", "created_at")

#: Appended to a section body that had to be shortened for the prompt budget.
TRUNCATION_MARKER = "\n[... truncated ...]"


# ---------------------------------------------------------------------------
# Shaping helpers (siblings of the ones in routers/monitoring.py)
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: Any) -> Optional[str]:
    """ISO-8601 for a timestamp, tolerating naive datetimes and plain strings."""
    if moment is None:
        return None
    if isinstance(moment, str):
        return moment
    iso = getattr(moment, "isoformat", None)
    if not callable(iso):
        return str(moment)
    value = moment
    tzinfo = getattr(value, "tzinfo", None)
    if tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    try:
        return value.astimezone(timezone.utc).isoformat()
    except Exception:  # noqa: BLE001 - a exotic cell must not kill a section
        return str(value)


def _row_as_dict(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    """Map one driver row onto ``columns``, whatever shape arrived.

    Cursors hand back tuples, SQLAlchemy hands back ``Row`` (``_mapping``),
    sqlite3 hands back ``Row`` (``keys()``) and test doubles hand back dicts. A
    short row yields ``None`` cells rather than an IndexError: a degraded read is
    information, a crash is not.
    """
    if row is None:
        return {column: None for column in columns}
    if isinstance(row, Mapping):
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


def _rows(result: Any) -> List[Any]:
    """Normalize whatever the driver returned into a list of rows."""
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


async def _select(adapter: Any, sql: str, params: Dict[str, Any]) -> List[Any]:
    """Read through whichever verb the adapter exposes (raises on real faults)."""
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return _rows(result)


# ---------------------------------------------------------------------------
# Section outcomes
# ---------------------------------------------------------------------------


class _Outcome(NamedTuple):
    """What one getter produced: the payload, plus how the manifest should read."""

    payload: Dict[str, Any]
    available: bool
    source: str
    note: str


def _sourced(fields: Dict[str, Any], *, source: str, note: str = "") -> _Outcome:
    """Evidence WAS obtained; publish it with its provenance attached."""
    payload: Dict[str, Any] = {"available": True, "source": source}
    payload.update(fields)
    return _Outcome(payload=payload, available=True, source=source, note=note)


def _gap(reason: str, *, source: str = "", note: str = "") -> _Outcome:
    """Evidence could NOT be obtained - and say precisely why."""
    payload: Dict[str, Any] = {"available": False, "reason": reason}
    if source:
        payload["source"] = source
    if note:
        payload["note"] = note
    return _Outcome(payload=payload, available=False, source=source, note=note or reason)


async def _guarded(label: str, produced: Any) -> _Outcome:
    """Run one getter and convert ANY fault into an honest gap.

    Wrapping here rather than inside each getter keeps the getters readable and
    guarantees there is no path - including a bug in our own shaping code - by
    which assembly explodes halfway through and loses every section gathered so
    far. Partial context, labelled, beats a traceback.
    """
    try:
        result = await produced if hasattr(produced, "__await__") else produced
        if not isinstance(result, _Outcome):  # pragma: no cover - programming error
            raise RuntimeError(f"{label} getter returned {type(result).__name__}")
        return result
    except Exception as exc:  # noqa: BLE001 - the whole point of this wrapper
        reason = f"{type(exc).__name__}: {exc}"
        logger.warning("remediation context section %s degraded: %s", label, reason)
        return _gap(reason, note=f"{label} could not be sourced")


# ---------------------------------------------------------------------------
# Section: trigger
# ---------------------------------------------------------------------------


def _section_trigger(project_id: str, drift_event: Any) -> _Outcome:
    """Echo the trigger VERBATIM. Interpretation is the agent's job, not ours.

    Rewriting an operator's note into tidier prose before it reaches the model
    would insert a translator into the audit chain; the words that were supplied
    are the words the proposal must be judged against.
    """
    if isinstance(drift_event, Mapping) and drift_event:
        return _sourced(
            {"event": dict(drift_event)},
            source="drift_event",
            note="caller-supplied trigger echoed verbatim",
        )
    return _sourced(
        {"event": {"source": "manual", "project_id": project_id}},
        source="manual",
        note="no upstream trigger captured; a human requested this proposal",
    )


# ---------------------------------------------------------------------------
# Section: repo_head
# ---------------------------------------------------------------------------


def _resolve_repo_root(project_id: str, explicit: Any, workspace_id: Any = None) -> Path:
    """Repository location: explicit kwarg, then env, then the workspace sandbox,
    then the project-id guess.

    WHY workspace before project: IaC sandboxes are keyed by WORKSPACE id (the
    drift scheduler probes ``$WORKSPACE_ROOT/<workspace_id>``); a project-id
    directory usually does not exist, so guessing it leaves the agent drafting
    blind. The project-id rung is kept ONLY for callers that have no workspace.
    """
    candidate = str(explicit or os.getenv(REPO_DIR_ENV, "") or "").strip()
    if not candidate:
        base = os.getenv(WORKSPACE_ROOT_ENV, "").strip() or DEFAULT_WORKSPACE_ROOT
        ws = str(workspace_id or "").strip()
        candidate = str(Path(base) / (ws or str(project_id)))
    return Path(candidate).expanduser()


def _looks_like_iac(path: Path) -> bool:
    name = path.name.lower()
    if path.suffix.lower() in IAC_SUFFIXES:
        return True
    return any(fnmatch.fnmatch(name, pattern) for pattern in IAC_GLOBS)


def _walk_iac_files(root: Path) -> List[Path]:
    """Sorted, deterministic listing of IaC-looking files beneath ``root``."""
    found: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # Prune in place: os.walk descends into whatever remains here.
        dirnames[:] = sorted(name for name in dirnames if name not in SKIPPED_DIRECTORIES)
        for filename in filenames:
            candidate = Path(dirpath) / filename
            if _looks_like_iac(candidate):
                found.append(candidate)
    return sorted(found)


def _read_repository_files(root: Path) -> Tuple[Dict[str, str], str]:
    """Read the bounded file set; return ``(files, truncation_note)``."""
    candidates = _walk_iac_files(root)
    files: Dict[str, str] = {}
    used = 0
    note = ""
    for position, path in enumerate(candidates):
        if position >= MAX_IAC_FILES:
            note = (
                f"stopped after {MAX_IAC_FILES} of {len(candidates)} IaC-looking files; "
                "the remainder were not read"
            )
            break
        try:
            raw = path.read_bytes()
        except OSError as exc:
            note = f"unreadable file skipped ({path.name}): {exc}"
            continue
        if used + len(raw) > MAX_REPO_BYTES:
            note = (
                f"byte budget ({MAX_REPO_BYTES}) exhausted after {len(files)} file(s); "
                "remaining files were not read"
            )
            break
        try:
            files[path.relative_to(root).as_posix()] = raw.decode("utf-8", "replace")
        except ValueError:  # pragma: no cover - path outside root is not reachable
            continue
        used += len(raw)
    return files, note


def _git(root: Path, argv: Sequence[str]) -> Optional[str]:
    """Run one read-only git query; ``None`` on any failure (never raises).

    Argv list + ``shell=False`` + timeout: a project id or path is DATA, never
    part of a command string, and a hung git process must not hang the worker.
    """
    try:
        completed = subprocess.run(
            ["git", *argv],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git %s unavailable in %s: %s", argv[0], root, exc)
        return None
    if completed.returncode != 0:
        logger.debug("git %s exited %s in %s", argv[0], completed.returncode, root)
        return None
    return (completed.stdout or "").strip()


def _section_repo_head(project_id: str, explicit_dir: Any, workspace_id: Any = None) -> _Outcome:
    """Desired state as CODE: the files at HEAD, plus recent commit subjects.

    Blocking I/O is acceptable here (bounded by :data:`MAX_IAC_FILES` and
    :data:`MAX_REPO_BYTES`, and local-only by construction) - the alternative, a
    thread hop per section, buys latency nobody measures at the cost of a subtle
    cancellation story.
    """
    root = _resolve_repo_root(project_id, explicit_dir, workspace_id)
    if not root.is_dir():
        return _gap(
            f"No repository directory at {root} (set {REPO_DIR_ENV} or mount the project "
            "checkout); the agent has not been shown the code it is asked to change.",
            source=str(root),
        )

    files, file_note = _read_repository_files(root)
    head_sha: Optional[str] = None
    log: List[str] = []
    git_note = ""
    source = f"filesystem:{root.as_posix()}"

    if (root / ".git").exists():
        head_sha = _git(root, GIT_REV_PARSE_ARGV)
        raw_log = _git(root, GIT_LOG_ARGV)
        log = [line for line in (raw_log or "").splitlines() if line.strip()]
        source = f"git+filesystem:{root.as_posix()}"
        if head_sha is None:
            git_note = "git repository present but `git rev-parse HEAD` produced nothing"
    elif not files:
        git_note = "directory exists but is not a git repository and holds no IaC files"

    fields: Dict[str, Any] = {
        "root": root.as_posix(),
        "head_sha": head_sha,
        "log": log,
        "files": files,
        "file_count": len(files),
    }
    if file_note:
        fields["truncation"] = file_note
    if git_note:
        fields["note"] = git_note
    combined_note = "; ".join(part for part in (file_note, git_note) if part)
    return _sourced(fields, source=source, note=combined_note)


# ---------------------------------------------------------------------------
# Section: state_summary
# ---------------------------------------------------------------------------


def _section_state_summary() -> _Outcome:
    """Declared unavailable ON PURPOSE - see the module docstring's honesty rule.

    The tempting implementation guesses at a state-index table. Guessing wrongly
    produces either a permanent gap disguised as a bug report or, worse, a query
    against a table that happens to exist with unrelated contents. Normalized
    state indexing has still not landed (unlike ``drift_events``, which arrived
    with migration 034), so the honest answer remains a named absence: the agent
    knows it has not seen state and must not narrate one.
    """
    return _gap(
        "State indexing has not landed; no normalized state artifact exists yet to summarize.",
        note="deliberate absence rather than a speculative query",
    )


# ---------------------------------------------------------------------------
# Section: live_attributes
# ---------------------------------------------------------------------------


async def _section_live_attributes(project_id: str, provider: Any) -> _Outcome:
    """Live cloud truth - unreachable today, but the seam is wired now.

    Refreshing requires cloud credentials scoped per project (F2.x/F5). Rather
    than bolt a boto3 call onto this module later, the injection point exists
    now: pass ``live_attrs_provider`` and its mapping is published as-is. A
    provider that raises or returns nothing degrades like every other gap.
    """
    if provider is None:
        return _gap("live cloud refresh lands with F2.x/F5 seams")
    try:
        produced = provider(project_id)
        if hasattr(produced, "__await__"):
            produced = await produced
    except Exception as exc:  # noqa: BLE001 - a broken provider is a gap, not a crash
        return _gap(f"{type(exc).__name__}: {exc}")
    if not isinstance(produced, Mapping) or not produced:
        return _gap("Injected live-attribute provider returned nothing usable")
    return _sourced(
        {"attributes": dict(produced)},
        source="live_attrs_provider",
        note="caller-supplied refresh; freshness and scope are the caller's claim",
    )


# ---------------------------------------------------------------------------
# Section: change_history
# ---------------------------------------------------------------------------


async def _section_change_history(adapter: Any, project_id: str, repo_payload: Any) -> _Outcome:
    """Who touched what recently: ``audit_logs`` fused with the git subject log.

    Matching on ``resource_id`` alone keeps the statement portable (no JSONB casts
    that behave differently per dialect) and cheap on an ordinary index. The git
    log is folded in because half of a project's history never reaches the audit
    table - it arrives as commits - and a change narrative missing either half is
    actively misleading.
    """
    commits: List[str] = []
    if isinstance(repo_payload, Mapping):
        commits = [str(line) for line in (repo_payload.get("log") or []) if str(line).strip()]

    if adapter is None:
        if commits:
            return _sourced(
                {"entries": [], "commits": commits, "counts": {"audit_entries": 0, "commits": len(commits)}},
                source="git log",
                note="no database adapter connected; audit history unavailable, commits only",
            )
        return _gap("No database adapter connected; change history cannot be sourced.")

    try:
        rows = await _select(
            adapter,
            _CHANGE_HISTORY_SQL,
            {"project_id": project_id, "limit": CHANGE_HISTORY_LIMIT},
        )
    except Exception as exc:  # noqa: BLE001 - dialects and fresh DBs both land here
        reason = f"{type(exc).__name__}: {exc}"
        if commits:
            return _sourced(
                {"entries": [], "commits": commits, "counts": {"audit_entries": 0, "commits": len(commits)}},
                source="git log",
                note=f"audit_logs unreadable ({reason}); showing repository commits only",
            )
        return _gap(reason)

    entries: List[Dict[str, Any]] = []
    for row in rows:
        record = _row_as_dict(row, _CHANGE_HISTORY_COLUMNS)
        entries.append(
            {
                "id": record.get("id"),
                "user_id": record.get("user_id"),
                "action": record.get("action"),
                "resource_type": record.get("resource_type"),
                "resource_id": record.get("resource_id"),
                "created_at": _iso(record.get("created_at")),
            }
        )
    note = "most recent audit entries for this project, newest first"
    if not entries and not commits:
        note = "no audit entries and no commits: this project has no recorded history"
    return _sourced(
        {
            "entries": entries,
            "commits": commits,
            "counts": {"audit_entries": len(entries), "commits": len(commits)},
        },
        source="audit_logs+git",
        note=note,
    )


# ---------------------------------------------------------------------------
# Section: policy_pack
# ---------------------------------------------------------------------------


def _section_policy_pack() -> _Outcome:
    """Which organisation rules the patch will be judged against (F7.12).

    Separate checkout, separate owners, READ-ONLY for every agent: a drafter that
    could amend the bundle would amend it towards a green pipeline. Publishing the
    version alongside the file list is what lets a reviewer say "this proposal was
    judged against policy vX", which is the difference between an opinion and an
    audit.
    """
    configured = os.getenv(POLICIES_DIR_ENV, "").strip()
    if not configured:
        return _gap(
            f"Policies repo bootstrap lands with F7.12 (set {POLICIES_DIR_ENV} to the "
            "iacgenie-policies checkout to publish the active bundle)."
        )

    root = Path(configured).expanduser()
    if not root.is_dir():
        return _gap(
            f"{POLICIES_DIR_ENV} does not point at a directory ({root})",
            source=str(root),
        )

    rule_files: List[str] = []
    truncated = False
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in POLICY_RULE_SUFFIXES:
            continue
        if len(rule_files) >= MAX_POLICY_FILES:
            truncated = True
            break
        rule_files.append(path.relative_to(root).as_posix())

    version: Optional[str] = None
    for name in POLICY_VERSION_FILENAMES:
        candidate = root / name
        if not candidate.is_file():
            continue
        try:
            lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            logger.warning("policy version file %s unreadable: %s", candidate, exc)
            continue
        version = lines[0].strip() if lines else None
        break

    fields: Dict[str, Any] = {
        "root": root.as_posix(),
        "version": version,
        "rule_files": rule_files,
        # Loud, machine-readable declaration of the read-only doctrine.
        "writable_by_agents": False,
    }
    if truncated:
        fields["truncation"] = f"listed the first {MAX_POLICY_FILES} rule file(s) only"
    if version is None:
        fields["note"] = "no VERSION file in the policies checkout; version unknown"
    return _sourced(
        fields,
        source=f"policies:{root.as_posix()}",
        note="read-only bundle; the drafting agent can never write to it",
    )


# ---------------------------------------------------------------------------
# Section: well_architected
# ---------------------------------------------------------------------------


def _derive_topics(drift_event: Any) -> List[str]:
    """Keyword hints for excerpt selection, taken from the trigger when present.

    Deliberately shallow: the tags a detector attaches are the only reliable
    signal at this stage, and inventing keywords from free text would drag the
    selection towards whatever vocabulary the trigger happened to use.
    """
    if not isinstance(drift_event, Mapping):
        return []
    collected: List[str] = []
    for key in (
        "topics",
        "tags",
        "labels",
        "categories",
        "resource_type",
        "attribute",
        "action",
        "severity",
        "classification",
        "service",
    ):
        value = drift_event.get(key)
        if isinstance(value, (list, tuple, set)):
            collected.extend(str(item) for item in value if str(item).strip())
        elif value not in (None, ""):
            collected.append(str(value))
    return collected


def _section_well_architected(drift_event: Any) -> _Outcome:
    """Curated framework excerpts relevant to the trigger's keywords.

    Provenance is stamped per excerpt by
    :mod:`services.remediation.well_architected`: this is a BUNDLED DIGEST, not a
    live AWS fetch, and the prompt inherits that wording so nobody upgrades it to
    scripture later.
    """
    topics = _derive_topics(drift_event)
    excerpts = well_architected.select_excerpts(topics, limit=WA_EXCERPT_LIMIT)
    note = (
        f"selected from a curated bundle for topics: {', '.join(topics)}"
        if topics
        else "keyword-less selection: pillar-spread sample from the curated bundle"
    )
    return _sourced(
        {
            "topics": topics,
            "excerpts": excerpts,
            "corpus_note": "curated bundle shipped with the platform; not a live AWS fetch",
        },
        source=well_architected.SEED_SOURCE,
        note=note,
    )


# ---------------------------------------------------------------------------
# Section: past_resolutions
# ---------------------------------------------------------------------------


async def _section_past_resolutions(adapter: Any, project_id: str) -> _Outcome:
    """Prior proposals for THIS project that reached a verdict.

    Recall is the cheapest institutional memory available: if this project has
    rejected the same fix twice, the agent should propose something different
    rather than re-litigating. Fresh databases simply lack the table, which is
    reported as a gap instead of an error.
    """
    if adapter is None:
        return _gap("No database adapter connected; prior proposals cannot be recalled.")

    placeholders = ", ".join(f"%(prior_status_{index})s" for index in range(len(PRIOR_RESOLUTION_STATUSES)))
    sql = _PRIOR_RESOLUTIONS_SQL_TEMPLATE.format(placeholders=placeholders)
    params: Dict[str, Any] = {
        "project_id": project_id,
        "limit": PRIOR_RESOLUTIONS_LIMIT,
    }
    params.update(
        {f"prior_status_{index}": status for index, status in enumerate(PRIOR_RESOLUTION_STATUSES)}
    )

    try:
        rows = await _select(adapter, sql, params)
    except Exception as exc:  # noqa: BLE001 - missing table on a fresh database
        return _gap(
            f"{type(exc).__name__}: {exc}",
            note="remediation_proposals may not exist yet (migration 023 not applied)",
        )

    proposals = [
        {
            "id": record.get("id"),
            "status": record.get("status"),
            "title": record.get("title"),
            "expected_outcome": record.get("expected_outcome"),
            "created_at": _iso(record.get("created_at")),
        }
        for record in (_row_as_dict(row, _PRIOR_RESOLUTION_COLUMNS) for row in rows)
    ]
    return _sourced(
        {"proposals": proposals, "count": len(proposals)},
        source="remediation_proposals",
        note="previous attempts for this project with a settled verdict, newest first",
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def assemble_context(
    project_id: str,
    *,
    drift_event: Optional[Dict[str, Any]] = None,
    adapter: Optional[Any] = None,
    now: Optional[datetime] = None,
    repo_dir: Optional[str] = None,
    live_attrs_provider: Optional[Any] = None,
    workspace_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble every section the drafter is allowed to know about.

    Returns ``{"project_id", "generated_at", "manifest", <eight sections>}``.
    Nothing here raises for environmental reasons: a missing checkout, a missing
    table and a missing credential all arrive as labelled gaps, because a
    proposal assembled from half the evidence is still worth reviewing provided
    everybody - human and model alike - can see which half is missing.

    ``workspace_id`` opts into the workspace-keyed sandbox layout
    (``WORKSPACE_ROOT/<workspace_id>``) for repo-head resolution; omitting it
    preserves the legacy project-id guess.
    """
    pid = str(project_id or "").strip()

    outcomes: Dict[str, _Outcome] = {}
    outcomes["trigger"] = await _guarded("trigger", _section_trigger(pid, drift_event))
    outcomes["repo_head"] = await _guarded(
        "repo_head", _section_repo_head(pid, repo_dir, workspace_id)
    )
    outcomes["state_summary"] = await _guarded("state_summary", _section_state_summary())
    outcomes["live_attributes"] = await _guarded(
        "live_attributes", _section_live_attributes(pid, live_attrs_provider)
    )
    outcomes["change_history"] = await _guarded(
        "change_history", _section_change_history(adapter, pid, outcomes["repo_head"].payload)
    )
    outcomes["policy_pack"] = await _guarded("policy_pack", _section_policy_pack())
    outcomes["well_architected"] = await _guarded(
        "well_architected", _section_well_architected(drift_event)
    )
    outcomes["past_resolutions"] = await _guarded(
        "past_resolutions", _section_past_resolutions(adapter, pid)
    )

    context: Dict[str, Any] = {
        "project_id": pid,
        "generated_at": _iso(now or _utc_now()),
        "manifest": {},
    }
    for name in SECTION_ORDER:
        outcome = outcomes.get(name) or _gap("section was not evaluated")
        context[name] = outcome.payload
        context["manifest"][name] = {
            "section": name,
            "available": bool(outcome.available),
            "source": outcome.source or None,
            "note": outcome.note or None,
        }
    return context


# ---------------------------------------------------------------------------
# Prompt rendering
# ---------------------------------------------------------------------------


def _render_block(section: Any, name: str) -> str:
    """One labelled block: heading, availability marker, then the payload."""
    heading = f"== {name.replace('_', ' ').upper()} =="
    payload = section if isinstance(section, Mapping) else {}
    available = bool(payload.get("available"))
    if available:
        marker = "[AVAILABLE]"
    else:
        reason = str(payload.get("reason") or "no reason recorded")
        marker = f"[UNAVAILABLE: {reason}]"
    body = {key: value for key, value in payload.items() if key not in ("available", "reason")}
    if not available:
        # A gap needs its reason (already in the marker) and little else; a bare
        # ``{"source": ...}`` echo would suggest there was something to show.
        body.pop("source", None)
        body.pop("note", None)
        if not body:
            return f"{heading}\n{marker}"
    rendered = json.dumps(body, indent=2, sort_keys=True, default=str)
    return f"{heading}\n{marker}\n{rendered}"


def _minimum_block_length(block: str) -> int:
    """Shortest faithful block: heading + availability marker + truncation note."""
    lines = block.split("\n")
    keep = "\n".join(lines[:2])
    return len(keep) + len(TRUNCATION_MARKER)


def _fit_blocks(blocks: List[str], budget: int) -> List[str]:
    """Shrink the LONGEST sections until the prompt fits, markers intact.

    Longest-first is deliberate: headings and availability markers are equally
    precious in every section, but a 40 KB file dump deserves less of the budget
    than the twelve-line trigger. Trimming from the tail preserves both the
    heading and the marker, and the explicit marker tells the model (and any
    reader) that what is missing was CUT, not absent. Each block is shaved at
    most once, which also guarantees this loop terminates.
    """
    total = sum(len(block) for block in blocks)
    shaved: set = set()
    while total > budget:
        eligible = [
            index
            for index, block in enumerate(blocks)
            if index not in shaved and len(block) > _minimum_block_length(block)
        ]
        if not eligible:
            break  # every section is already at its irreducible minimum
        widest = max(eligible, key=lambda index: len(blocks[index]))
        victim = blocks[widest]
        keep = max(_minimum_block_length(victim), len(victim) - (total - budget))
        trimmed = victim[:keep].rstrip() + TRUNCATION_MARKER
        shaved.add(widest)
        if len(trimmed) >= len(victim):
            continue  # rounding left nothing to give; move on to the next-largest
        blocks[widest] = trimmed
        total -= len(victim) - len(trimmed)
    return blocks


def render_context_for_prompt(context: Dict[str, Any], *, max_chars: int = 60000) -> str:
    """Deterministic plaintext rendering of an assembled context.

    Fixed section order, ``== HEADING ==`` banners and a mandatory
    ``[AVAILABLE]``/``[UNAVAILABLE: reason]`` line under each banner: the model
    must never have to infer whether a silence means "nothing found" or "we never
    looked". Oversized prompts are shortened by trimming the biggest bodies, and
    the availability markers survive every trim because they are the only part a
    reviewer can hold the model to.
    """
    if not isinstance(context, Mapping):
        return ""
    try:
        budget = max(2000, int(max_chars))
    except (TypeError, ValueError):
        budget = 60000

    preamble = (
        f"IaCGenie remediation context for project "
        f"{context.get('project_id') or '?'}, generated {context.get('generated_at') or 'unknown'}.\n"
        "Sections marked UNAVAILABLE carry no evidence: do not speculate about them."
    )
    blocks = [_render_block(context.get(name), name) for name in SECTION_ORDER]
    fitted = _fit_blocks(blocks, max(1000, budget - len(preamble)))
    return f"{preamble}\n\n" + "\n\n".join(fitted) + "\n"
