# SPDX-License-Identifier: MPL-2.0
"""Turning CONFIGURATION-MANAGEMENT verify output into drift EVENTS (F2.7).

Migration 034 created ``drift_events.source`` so producers other than the
OpenTofu sandbox sweeper could contribute rows WITHOUT a second table, and
migration 021 gave ``drift_scans`` its ``layer`` + ``tool`` columns for the same
expansion. This module is that expansion arriving: three adapters that read what
a configuration-management TOOL SAID ABOUT ITSELF and write the same normalized
rows Layer A writes.

Layer A asks "does this sandbox differ from the code?". Layer B asks "do these
MANAGED NODES differ from what the manifests say?", answered by the tools that
own those nodes:

====================================  ==================================================
producer                              what the runner actually executes
====================================  ==================================================
ansible                               ``ansible-playbook site.yml --check --diff``
chef                                  InSpec report JSON, or a why-run client log
puppet                                ``bolt plan show --noop`` / ``puppet`` noop
====================================  ==================================================

PUBLIC SURFACE
==============

=======================================================  ====================================
:func:`classify_chef` / :func:`classify_puppet` /        PURE verdict + attributed entries.
:func:`classify_ansible`                                 Never raise, never touch a socket.
:func:`compute_fact_delta`                               Yesterday's facts -> today's drift.
:coroutine:`record_events_for_cm_run`                    Write one run's events.
:coroutine:`normalize_completed_verify_run`              Classify + ledger + record (the hook).
:coroutine:`maybe_track_facts`                           Opt-in snapshot storage.
:coroutine:`latest_fact_snapshot`                        Baseline for the next comparison.
:coroutine:`fetch_puppetdb_facts`                        Env-gated PuppetDB read.
=======================================================  ====================================

ADDRESS VOCABULARY (Layer B speaks in the tool's own nouns)
===========================================================
There is no tofu address to borrow, so each adapter mints addresses in its own
grammar and prefixes the pseudo-resources that are not resources at all. A
consumer can tell them apart by the prefix, and an unprefixed address is always
something the tool itself named:

* chef InSpec  - ``control:<control-id>`` (one control that failed its assertions);
* chef why-run - the resource/address string the client announced
  (``package[htop]`` when the log names one, the announcement line otherwise);
* puppet       - ``Type[Title]`` (catalog/resource form, e.g. ``File[/etc/motd]``),
  facts as ``fact:<dotted.name>``;
* ansible      - unified-diff FILE PATHS (``/etc/ssh/sshd_config``), changed-host
  aggregates as ``host:<hostname>``, facts as ``fact:<dotted.name>``.

THE FOUR INVARIANTS CARRIED OVER FROM :mod:`services.drift.events`
==================================================================
They are mirrored EXACTLY, because a finding that is only sometimes trustworthy
is worse than no findings:

1. RECORDING NEVER LOSES A VERDICT. A verify run classified ``drift_detected``
   knows something differs. Unparsable, truncated or unfamiliar tool output
   yields ONE AGGREGATE EVENT with a NULL ``resource_address`` - never silence,
   which would make "we could not read it" indistinguishable from "fine".
2. IDEMPOTENCE PER ``scan_id``. Here ``scan_id`` is the ``cm_runs.id`` that
   produced the observation, so a redelivered Celery message cannot triple
   every finding.
3. NORMALIZERS NEVER RAISE. The run already spent its wall clock talking to real
   machines and wrote its terminal state; losing normalization must not
   retroactively invalidate it. Every fault is logged and swallowed.
4. ``detected_at`` IS THE PROBE'S. Copied from the run's ``finished_at``, so a
   late normalizer does not age findings that already happened. Values stay
   STRINGS: a CM tool renders ``"80"`` or ``80`` depending on the fact source,
   and coercing would fabricate precision nobody offered.

ONE MORE, SPECIFIC TO THIS LAYER: SIMULATION IS NOT EVIDENCE
=============================================================
A chef client in why-run mode ANNOUNCES what it would do; it measures nothing.
Those entries carry ``advisory_only = True`` so the inbox can rank proven
divergence above a prediction. Puppet noop and ansible check mode DO compare
live systems and are marked ``advisory_only = False``. The flag is a statement
about epistemics, not importance.

WHAT IS DELIBERATELY NOT DONE
=============================
* No structured reporters. ``tofu show -json`` is the long-term answer for Layer
  A; the CM equivalents (``inspec exec --reporter json``, ``bolt --format json``)
  need runner-image work this card declines. Text scraping is what ships, and it
  degrades to the aggregate floor rather than to silence.
* No converging. Every producer here is side-effect-free by construction;
  repairing what was observed is the guarded remediation loop (F7.x).
* No chef InSpec EXECUTABLE assumption. ``IMAGE_BUNDLED_PROGRAMS['chef']`` ships
  no ``inspec`` binary (library-only image, disclosed in :mod:`services.cm_runner`),
  so the chef adapter ingests whatever report or why-run text a run's
  ``log_tail`` happens to carry and tolerates its absence completely.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from services.drift.events import (
    DEFAULT_SEVERITY,
    _INSERT_EVENT_SQL,
    _already_normalized,
    _event_params,
)
from services.drift.scheduler import (
    CLASSIFICATION_DRIFT_DETECTED,
    CLASSIFICATION_FAILED,
    CLASSIFICATION_IN_SYNC,
    SAFE_NAME_RE,
    SCAN_LAYER_B,
    _as_utc,
    _execute_write,
    _persist_scan,
    _row_mapper,
    _rows,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary (mirrored by migration 038 and routers/drift.py)
# ---------------------------------------------------------------------------

#: Producer labels for the three supported configuration managers. Spellings
#: match ``cm_bindings.cm_type`` (CHECK-constrained in migration 017), so a
#: binding row maps straight onto an event row without a translation table.
SOURCE_CHEF = "chef"
SOURCE_PUPPET = "puppet"
SOURCE_ANSIBLE = "ansible"

#: cm_type -> drift_events.source. Identity today, kept as a MAP because the
#: two vocabularies are separately owned: a future cm_type ('salt') extends one
#: side without renaming the other.
SOURCE_BY_CM_TYPE: Dict[str, str] = {
    SOURCE_CHEF: SOURCE_CHEF,
    SOURCE_PUPPET: SOURCE_PUPPET,
    SOURCE_ANSIBLE: SOURCE_ANSIBLE,
}

#: Last-resort producer label. ``drift_events.source`` is NOT NULL, so a run
#: whose cm_type somehow reached this module unmapped still deserves its
#: findings; the label is deliberately distinct from every real producer so the
#: anomaly stays visible in a GROUP BY rather than masquerading as one of them.
UNKNOWN_SOURCE_FALLBACK = "cm"

#: Prefix for pseudo-addresses: things that are not resources but ARE the thing
#: that drifted. Prefixed so a consumer can never mistake one for a real
#: catalog entry, and so ``LIKE 'control:%'`` answers "how much of this is
#: compliance rather than configuration?".
CONTROL_ADDRESS_PREFIX = "control:"
HOST_ADDRESS_PREFIX = "host:"
FACT_ADDRESS_PREFIX = "fact:"

#: Deepest fact nesting flattened into dotted paths. Four levels is deeper than
#: any facts schema in practice (``network.interfaces.eth0.mtu``); the ceiling
#: exists so a pathological payload cannot blow the recursion or the row size.
FACT_MAX_DEPTH = 4

#: Timeout for the optional PuppetDB round trip (seconds). Short on purpose:
#: fact tracking is BEST EFFORT and a hung HTTP call must never hold a verify
#: run hostage.
PUPPETDB_TIMEOUT_SECONDS = 5.0

#: Environment knobs. Both optional - unset means "feature off", which is the
#: default posture for anything that contacts an external system.
PUPPETDB_URL_ENV = "PUPPETDB_URL"
PUPPETDB_TOKEN_ENV = "PUPPETDB_TOKEN"


# ---------------------------------------------------------------------------
# Output grammars (best-effort TEXT scraping - degradation is designed for)
# ---------------------------------------------------------------------------

# -- chef ------------------------------------------------------------------

#: ``Running in why-run mode`` / ``Why-Run Mode: enabled`` - the banner that
#: tells us the following announcements are SIMULATED. Matched loosely because
#: chef-client phrasing has varied across major versions.
_CHEF_WHY_RUN_BANNER_RE = re.compile(r"why[\s_-]?run\s+mode", re.IGNORECASE)

#: ``package[htop] action install would be updated`` - the per-resource
#: announcement. Two relaxations over a textbook grammar, both bought by real
#: output: the verb may be preceded by ``be`` (``would be created``) and the
#: ADDRESS is whatever non-space run precedes the verb, because chef prefixes
#: announcements with recipes/actions (``recipe[base] :: package[htop] action
#: install``) and demanding a word-class would drop the line entirely.
_CHEF_ANNOUNCE_RE = re.compile(
    r"^(?P<prefix>\S.*?)\s+(?:will|would)\s+(?:be\s+)?"
    r"(?P<verb>created|modified|updated|deleted)\b",
    re.IGNORECASE,
)

#: ``type[title]`` - chef's native resource addressing. Used to NARROW the
#: announcement prefix to the resource it is really about, falling back to the
#: whole prefix when the line names none.
_CHEF_RESOURCE_RE = re.compile(r"\b[a-z][a-z0-9_]*\[[^\[\]]+\]")

#: Announcement verb -> event action (Layer A's vocabulary, not chef's).
CHEF_ACTION_BY_VERB: Dict[str, Optional[str]] = {
    "created": "create",
    "modified": "update",
    "updated": "update",
    "deleted": "delete",
}

# -- puppet ----------------------------------------------------------------

#: ``File[/etc/motd]`` - puppet's catalog/resource addressing. Bracket pairs
#: only: a Title may contain spaces, slashes and colons, and a word-class would
#: silently miss every titled resource with a space in it.
_PUPPET_ADDRESS_RE = re.compile(r"\b[A-Z][A-Za-z0-9_]*\[[^\[\]]+\]")

#: Catalog paths lead with their STAGE (``/Stage[main]/Main/File[/etc/motd]``),
#: which is also a bracket pair - and the wrong one to report. Naming it here
#: keeps the address pointed at the RESOURCE rather than at the compilation
#: phase every resource shares.
_PUPPET_NON_RESOURCE_TYPES = ("Stage",)

#: ``ensure: returns: absent, should => present`` - the property-change shape
#: puppet's transaction printer uses for a value it intends to repair.
_PUPPET_RETURNS_SHOULD_RE = re.compile(
    r"(?P<prop>[A-Za-z_][\w]*)\s*:?\s*returns:\s*(?P<before>\S+?),\s*"
    r"should\s*=>\s*(?P<after>\S+)"
)

#: ``content: defined 'alpha' as 'beta'`` - the alternate spelling of the same
#: fact (transaction "defined X as Y"), quoted on both sides.
_PUPPET_DEFINED_AS_RE = re.compile(
    r"defined\s+'(?P<before>[^']*)'\s+as\s+'(?P<after>[^']*)'"
)

#: ``content changed '{md5}aaa' to '{md5}bbb'`` / ``ensure changed 'present'
#: to 'latest'`` - bolt's and puppet's shared "X changed" phrasing, quoted on
#: both sides so the OLD and NEW values can be recorded alongside the address.
_PUPPET_CHANGED_RE = re.compile(
    r"(?P<prop>[A-Za-z_][\w.]*)\s+(?:has\s+)?changed\s+"
    r"'(?P<before>[^']*)'\s+to\s+'(?P<after>[^']*)'",
    re.IGNORECASE,
)


def _puppet_address(line: str) -> Optional[str]:
    """The resource a transaction line is about, or ``None``.

    Innermost wins: a catalog path nests several bracket pairs and only the
    deepest one names something a human can act on.
    """
    found = _PUPPET_ADDRESS_RE.findall(line)
    if not found:
        return None
    resources = [
        candidate
        for candidate in found
        if candidate.partition("[")[0] not in _PUPPET_NON_RESOURCE_TYPES
    ]
    return (resources[-1] if resources else found[-1]).strip()

#: Anything asserting REMOVAL. Checked before the generic change shapes so a
#: deletion is never filed as an update (irreversible-versus-reversible is the
#: single most consequential distinction the severity ranking makes).
_PUPPET_ABSENT_RE = re.compile(r"\b(absent|purged|undefined|removed)\b", re.IGNORECASE)

#: Creation markers in noop output.
_PUPPET_CREATE_RE = re.compile(r"\b(?:creat(?:es|ing|ed)|would\s+create)\b", re.IGNORECASE)

#: Tallies. ``Changed 3 resources:`` / ``Changed: 2`` / ``Changes: 2`` carry a
#: COUNT; ``Not changed`` / ``Nothing to change`` carry a NEGATIVE result. The
#: numeric variant requires digits directly after the keyword so that the phrase
#: "Not changed" cannot be mistaken for a positive count.
_PUPPET_CHANGED_COUNT_RE = re.compile(r"\bchang(?:es|ed)\b\s*:?\s*(\d+)", re.IGNORECASE)
_PUPPET_CLEAN_TALLY_RE = re.compile(
    r"\bnot changed\b|\bnothing to change\b|\bno changes?\b", re.IGNORECASE
)

#: Banner announcing a noop run (either flavour of puppet verify command).
_PUPPET_NOOP_BANNER_RE = re.compile(r"\bnoop\b|--noop|-n\b", re.IGNORECASE)

# -- ansible ---------------------------------------------------------------

#: ``localhost : ok=3 changed=1 unreachable=0 failed=0 ...`` - the recap is the
#: only line in the whole output that summarises the PLAY rather than a task.
_ANSIBLE_RECAP_RE = re.compile(
    r"ok=(?P<ok>\d+)\s+changed=(?P<changed>\d+).*?unreachable=(?P<unreachable>\d+)"
)

#: ``+++ b/etc/ssh/sshd_config`` - unified-diff file header opened by --diff.
#: The decoration VARIES by diff backend (``b/`` for git-flavoured output,
#: ``after:/path`` or ``after=path`` for ansible's own plugins, a bare absolute
#: path for stock GNU diff), so the header is read loosely and normalised by
#: :func:`_ansible_diff_path` rather than matched against one spelling.
_ANSIBLE_DIFF_FILE_RE = re.compile(r"^\+\+\+[ \t]*(?P<rest>\S.*)$")

#: Prefixes git-flavoured diffs decorate paths with.
_ANSIBLE_DIFF_DECORATIONS = ("b/", "a/")


def _ansible_diff_path(rest: str) -> str:
    """Normalise a ``+++`` header remainder into a single path string."""
    token = str(rest).split("\t", 1)[0].strip()
    if "=" in token:
        token = token.split("=", 1)[1].strip()
    elif ":" in token and "/" not in token.split(":", 1)[0]:
        # ``after:/etc/ssh/sshd_config`` - the label carries no slash, the
        # value does, so splitting on the FIRST colon is unambiguous.
        token = token.split(":", 1)[1].strip()
    for decoration in _ANSIBLE_DIFF_DECORATIONS:
        if token.startswith(decoration):
            token = token[len(decoration):]
            break
    return token.strip()

#: ``--- /dev/null`` - the file did not exist before this playbook ran.
_ANSIBLE_FROM_NOTHING_RE = re.compile(r"^--- /dev/null")

#: ``changed: [web01, web02]`` - a TASK-level result naming the hosts it moved.
_ANSIBLE_CHANGED_HOSTS_RE = re.compile(r"^changed:\s*\[(?P<hosts>[^\]]+)\]", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Entry factory (one shape, three dialects)
# ---------------------------------------------------------------------------


def _entry(
    resource_address: Optional[str],
    action: Optional[str],
    changes: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    advisory_only: bool = False,
) -> Dict[str, Any]:
    """Build ONE Layer-B entry - a superset of :func:`events.parse_plan_diff`'s.

    The extra member is ``advisory_only``: whether the producer MEASURED the
    divergence or merely predicted it. Everything else about the shape is shared
    with Layer A on purpose, so the recorder has exactly one thing to write.
    """
    return {
        "resource_address": resource_address,
        "action": action,
        "changes": [dict(change) for change in (changes or ())],
        "advisory_only": bool(advisory_only),
    }


def _change(attribute: str, before: Any, after: Any) -> Dict[str, str]:
    """One attribute delta. Strings in, strings OUT - no type inference."""
    return {"attribute": str(attribute), "before": str(before), "after": str(after)}


def _verdict(
    classification: str,
    entries: Sequence[Mapping[str, Any]],
) -> Tuple[str, List[Dict[str, Any]]]:
    """Pair a classification with freshly-copied entries (callers may mutate)."""
    return classification, [dict(entry) for entry in entries]


def _floor(reason: str) -> Tuple[str, List[Dict[str, Any]]]:
    """The AGGREGATE FALLBACK: drift we know about but cannot attribute.

    Returned by every classifier when the output was recognised as belonging to
    the tool yet yielded no attributable finding. Returning ``('failed', [])``
    here would be the tempting shortcut and it is WRONG: the run COMPLETED, so
    labelling it failed misreports the probe, and returning ``in_sync`` would
    actively hide a divergence. ``drift_detected`` with no entries makes the
    recorder write the one unconditional aggregate event instead.
    """
    logger.debug("cm drift classification fell back to the aggregate floor: %s", reason)
    return CLASSIFICATION_DRIFT_DETECTED, []


def _iter_control_dicts(payload: Any) -> List[Dict[str, Any]]:
    """Collect InSpec CONTROL dictionaries out of a parsed report.

    Tolerant of the two layouts the reporter family emits: a flat ``controls``
    list at the top level, and the profile-nested ``profiles[].controls[]``
    shape a multi-profile scan produces. Anything else yields ``[]``.
    """
    collected: List[Dict[str, Any]] = []
    if isinstance(payload, Mapping):
        candidates: List[Any] = [payload.get("controls")]
        for profile in payload.get("profiles") or ():
            if isinstance(profile, Mapping):
                candidates.append(profile.get("controls"))
        if isinstance(payload.get("control"), Mapping):
            candidates.append([payload.get("control")])
    elif isinstance(payload, list):
        candidates = [payload]
    for candidate in candidates:
        if isinstance(candidate, (list, tuple)):
            collected.extend(item for item in candidate if isinstance(item, Mapping))
    return collected


# ---------------------------------------------------------------------------
# chef: InSpec report JSON, or a why-run announcement log
# ---------------------------------------------------------------------------


def _chef_json_entries(payload: Any) -> Optional[List[Dict[str, Any]]]:
    """Failed CONTROLS from an InSpec report, or ``None`` if this is not one.

    ``None`` (rather than ``[]``) means "the JSON parsed but carried no control
    structure at all", which is a DIFFERENT answer from "parsed, and every
    control passed": the former is unreadable output needing the aggregate
    floor, the latter is a genuine clean bill of health.
    """
    controls = _iter_control_dicts(payload)
    if not controls:
        return None

    entries: List[Dict[str, Any]] = []
    for control in controls:
        results = control.get("results")
        result_list = [item for item in results if isinstance(item, Mapping)] if isinstance(
            results, (list, tuple)
        ) else []
        control_id = str(control.get("id") or "").strip()
        for result in result_list:
            identified = str(result.get("control_id") or "").strip()
            if identified:
                control_id = identified
                break
        # A control FAILS when the control says so OR when any of its results
        # does: the reporter family disagrees about which of the two carries the
        # verdict (flat reports set ``status`` on the control, profile-scoped
        # reports set it per result), and scoring only one of them would report
        # a clean bill of health over a breached profile.
        statuses = {str(control.get("status") or "").strip().lower()}
        statuses.update(str(result.get("status") or "").strip().lower() for result in result_list)
        if "failed" not in statuses:
            continue
        entries.append(
            _entry(
                f"{CONTROL_ADDRESS_PREFIX}{control_id or 'unknown'}",
                "update",
                [_change("status", "passed", "failed")],
            )
        )
    return entries


def _chef_announcement(line: str) -> Optional[Dict[str, Any]]:
    """One why-run announcement line -> an ADVISORY entry, or ``None``."""
    match = _CHEF_ANNOUNCE_RE.match(line)
    if match is None:
        return None
    prefix = match.group("prefix").strip()
    resources = _CHEF_RESOURCE_RE.findall(prefix)
    # Narrow to the resource the line is really about: chef prefixes
    # announcements with recipes/tasks, and an address nobody can click is not
    # an address. Falls back to the whole prefix when no bracketed resource is
    # present (older chefs announce bare titles).
    address = resources[-1].strip() if resources else prefix
    action = CHEF_ACTION_BY_VERB.get(match.group("verb").strip().lower())
    return _entry(address, action, advisory_only=True)


def classify_chef(log_output: Optional[str]) -> Tuple[str, List[Dict[str, Any]]]:
    """Verdict + entries for a chef run's captured output.

    Two mutually exclusive readings, picked by the first character:

    * JSON (starts with ``{``/``[``) is treated as an InSpec report and scored
      by FAILED CONTROLS. Entries carry ``advisory_only = False``: a control
      that failed its assertions measured something concrete.
    * TEXT is read as a why-run/client announcement log. EVERY entry from this
      path is ``advisory_only = True``, because Chef engineering is explicit
      that why-run simulates rather than verifies - presenting a prediction as
      a measurement is how an inbox loses credibility.

    Recognised formats with nothing to report score ``in_sync``; output that is
    neither (a plain converge log, a crash trace) scores the aggregate floor.
    Never raises.
    """
    if not isinstance(log_output, str) or not log_output.strip():
        return _floor("chef: empty output")

    text = log_output.strip()
    if text[0] in "{[":
        try:
            payload = json.loads(text)
        except (TypeError, ValueError) as exc:
            logger.debug("chef log claims JSON but does not parse: %s", exc)
            return _floor("chef: malformed JSON payload")
        entries = _chef_json_entries(payload)
        if entries is None:
            return _floor("chef: JSON without a recognisable control structure")
        verdict = CLASSIFICATION_DRIFT_DETECTED if entries else CLASSIFICATION_IN_SYNC
        return _verdict(verdict, entries)

    entries: List[Dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        announced = _chef_announcement(line)
        if announced is not None:
            entries.append(announced)

    if entries:
        return _verdict(CLASSIFICATION_DRIFT_DETECTED, entries)
    if _CHEF_WHY_RUN_BANNER_RE.search(text):
        # A why-run that announced nothing is a real, trustworthy "no drift".
        return _verdict(CLASSIFICATION_IN_SYNC, [])
    return _floor("chef: output is neither an InSpec report nor a why-run log")


# ---------------------------------------------------------------------------
# puppet: bolt noop results, puppet noop transactions, fact deltas
# ---------------------------------------------------------------------------


def _puppet_action(line: str) -> Optional[str]:
    """Action implied by one transaction line (delete beats create beats update)."""
    if _PUPPET_ABSENT_RE.search(line):
        # Removal wins over every softer reading: filing a purge as an update
        # would under-rank the one action that cannot be undone by rerunning.
        return "delete"
    if _PUPPET_CREATE_RE.search(line):
        return "create"
    if (
        _PUPPET_RETURNS_SHOULD_RE.search(line)
        or _PUPPET_DEFINED_AS_RE.search(line)
        or _PUPPET_CHANGED_RE.search(line)
    ):
        return "update"
    return None


def classify_puppet(log_output: Optional[str]) -> Tuple[str, List[Dict[str, Any]]]:
    """Verdict + entries for a puppet/bolt noop run.

    Reads three overlapping shapes, because the two verify commands print
    differently and a fleet runs both:

    * ``bolt plan show --noop`` result blocks (node summaries plus a
      ``Changes:``/``Nothing to change`` verdict);
    * ``puppet`` noop catalog transactions
      (``Notice: /Stage[main]/Main/File[/etc/motd]/content: ...``);
    * property-change fragments (``returns: X, should => Y`` and
      ``defined 'X' as 'Y'``), which is what both of the above reduce to.

    Addresses are the catalog's own ``Type[Title]`` pairs. Unlike chef, EVERY
    entry is ``advisory_only = False``: a noop transaction is computed from the
    LIVE system's current properties, so it is a truthful simulation rather than
    a prediction. Tally lines (``Changed 3 resources``) settle the verdict when
    no individual transaction was attributable. Never raises.
    """
    if not isinstance(log_output, str) or not log_output.strip():
        return _floor("puppet: empty output")

    text = log_output.strip()
    entries: List[Dict[str, Any]] = []
    saw_transaction = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        address = _puppet_address(line)
        if address is None:
            continue
        action = _puppet_action(line)
        if action is None:
            continue
        saw_transaction = True
        changes: List[Dict[str, Any]] = []
        returns_should = _PUPPET_RETURNS_SHOULD_RE.search(line)
        defined_as = _PUPPET_DEFINED_AS_RE.search(line)
        changed_pair = _PUPPET_CHANGED_RE.search(line)
        if returns_should is not None:
            changes.append(
                _change(
                    returns_should.group("prop"),
                    returns_should.group("before"),
                    returns_should.group("after"),
                )
            )
        elif defined_as is not None:
            changes.append(
                _change("property", defined_as.group("before"), defined_as.group("after"))
            )
        elif changed_pair is not None:
            changes.append(
                _change(
                    changed_pair.group("prop"),
                    changed_pair.group("before"),
                    changed_pair.group("after"),
                )
            )
        entries.append(_entry(address, action, changes))

    changed_counts = [
        int(found) for found in (_PUPPET_CHANGED_COUNT_RE.findall(text)) if str(found).isdigit()
    ]
    tallest = max(changed_counts) if changed_counts else 0
    clean = bool(_PUPPET_CLEAN_TALLY_RE.search(text))
    recognised = saw_transaction or clean or bool(_PUPPET_NOOP_BANNER_RE.search(text))

    if entries:
        return _verdict(CLASSIFICATION_DRIFT_DETECTED, entries)
    if tallest > 0:
        # The tool counted changes it did not (yet) attribute line by line.
        return _floor(f"puppet: tally reports {tallest} changed resource(s)")
    if recognised:
        return _verdict(CLASSIFICATION_IN_SYNC, [])
    return _floor("puppet: output is neither a noop transaction log nor a tally")


# ---------------------------------------------------------------------------
# ansible: --check --diff output
# ---------------------------------------------------------------------------


class _DiffCollector:
    """Accumulates one unified-diff body into an entry.

    Deliberately dumb: it counts ``-``/``+`` BODY lines and remembers whether
    the file appeared from nowhere. Attribute-level attribution would need the
    file's prior content, which ``--diff`` never transmits.
    """

    __slots__ = ("path", "adds", "removes", "from_nothing")

    def __init__(self, path: str, *, from_nothing: bool = False) -> None:
        self.path = path
        self.adds = 0
        self.removes = 0
        self.from_nothing = from_nothing

    def feed(self, line: str) -> None:
        """Count one BODY line. Headers are handled by the caller."""
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            if line.startswith("+"):
                self.adds += 1
            else:
                self.removes += 1

    def entry(self) -> Dict[str, Any]:
        if self.from_nothing and self.removes == 0:
            action = "create"
        elif self.adds == 0 and self.removes > 0:
            action = "delete"
        else:
            action = "update"
        return _entry(
            self.path,
            action,
            [_change("diff_lines", f"-{self.removes}", f"+{self.adds}")],
        )


def classify_ansible(log_output: Optional[str]) -> Tuple[str, List[Dict[str, Any]]]:
    """Verdict + entries for an ``ansible-playbook --check --diff`` run.

    Harvests THREE independent signals, in decreasing order of usefulness:

    * unified-diff hunks (``+++ b/path``) - FILE-level findings, the closest
      thing to a resource address ansible offers in check mode;
    * task results naming changed hosts (``changed: [web01, web02]``) - one
      aggregate entry per host, because "the task fired on these nodes" is the
      only host-grained fact the recap encodes;
    * the ``PLAY RECAP`` line - settles the verdict and exposes unreachable
      hosts, which INVALIDATE a verdict rather than contributing to one.

    ``changed=0`` with a recap present is a genuine ``in_sync``. An
    unreachable/non-zero-recap play with nothing else to read scores the
    aggregate floor. Never raises.
    """
    if not isinstance(log_output, str) or not log_output.strip():
        return _floor("ansible: empty output")

    text = log_output.strip()
    entries: List[Dict[str, Any]] = []
    collector: Optional[_DiffCollector] = None
    #: ``--- /dev/null`` precedes its ``+++ b/path`` header, so the "came from
    #: nowhere" fact has to survive the gap between the two lines.
    pending_creation = False

    def close_collector() -> None:
        nonlocal collector
        if collector is not None and (collector.adds or collector.removes):
            entries.append(collector.entry())
        collector = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        if _ANSIBLE_FROM_NOTHING_RE.match(stripped):
            close_collector()
            pending_creation = True
            continue

        header = _ANSIBLE_DIFF_FILE_RE.match(stripped)
        if header is not None:
            close_collector()
            path = _ansible_diff_path(header.group("rest"))
            if path:
                collector = _DiffCollector(path, from_nothing=pending_creation)
            pending_creation = False
            continue

        if collector is not None:
            collector.feed(stripped)
            continue

        hosts = _ANSIBLE_CHANGED_HOSTS_RE.match(stripped)
        if hosts is not None:
            for host in hosts.group("hosts").split(","):
                name = host.strip()
                if name:
                    entries.append(_entry(f"{HOST_ADDRESS_PREFIX}{name}", "update", []))
            continue

    close_collector()

    # The recap is searched ONCE over the whole capture: it is a unique line,
    # and hunting it inside the loop would couple it to whichever diff hunk
    # happened to be open when it arrived.
    recap = _ANSIBLE_RECAP_RE.search(text)

    if entries:
        return _verdict(CLASSIFICATION_DRIFT_DETECTED, entries)

    if recap is None:
        return _floor("ansible: no PLAY RECAP and no attributable diff")

    changed = int(recap.group("changed") or 0)
    unreachable = int(recap.group("unreachable") or 0)
    if changed > 0:
        # Something changed according to the recap, but no diff/task line
        # explained it - the classic truncated-tail case.
        return _floor(f"ansible: recap reports changed={changed}")
    if unreachable > 0:
        # Nodes that could not be reached make the remaining verdict UNSOUND,
        # not merely incomplete: reporting "in_sync" would claim knowledge of
        # machines nobody spoke to.
        logger.info("ansible verify had %s unreachable host(s)", unreachable)
        return CLASSIFICATION_FAILED, []
    return _verdict(CLASSIFICATION_IN_SYNC, [])


#: Classifier registry. Keyed by drift ``source`` (= cm_type), so the
#: orchestrator picks one without a switch statement.
CLASSIFY_BY_SOURCE: Dict[str, Any] = {
    SOURCE_CHEF: classify_chef,
    SOURCE_PUPPET: classify_puppet,
    SOURCE_ANSIBLE: classify_ansible,
}


# ---------------------------------------------------------------------------
# Fact deltas (opt-in configuration memory - see cm_fact_snapshots, 038)
# ---------------------------------------------------------------------------


def _stringify_fact(value: Any) -> str:
    """Render one fact value as a STRING, preserving what the tool sent.

    Lists compare by ``repr`` because a fact that IS a list (``mounts``,
    ``interfaces``) has no scalar rendering, and comparing element-wise would
    invent an ordering the source never guaranteed.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        # Elements are stringified BEFORE repr so ``[80]`` and ``["80"]`` render
        # alike: a port number is a port number however the fact source typed it.
        return repr([str(item) for item in value])
    if isinstance(value, (set, frozenset)):
        # Sets have no stable order; sorting keeps the comparison deterministic.
        return repr(sorted(str(item) for item in value))
    if value is None:
        return ""
    return str(value)


def _flatten_facts(value: Any, prefix: str = "", depth: int = 0) -> Dict[str, str]:
    """Nested mapping -> ``{'dotted.path': 'stringified value'}``.

    Empty mappings collapse to a leaf (``"{}"``) rather than vanishing: a key
    that APPEARED but is empty is still a change, and dropping it would hide
    exactly the kind of silent restructuring fact tracking exists to catch.
    """
    flattened: Dict[str, str] = {}
    if isinstance(value, Mapping):
        if not value or depth >= FACT_MAX_DEPTH:
            flattened[prefix] = _stringify_fact(value)
            return flattened
        for key, nested in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            flattened.update(_flatten_facts(nested, path, depth + 1))
        return flattened
    flattened[prefix] = _stringify_fact(value)
    return flattened


def compute_fact_delta(
    before: Optional[Mapping[str, Any]],
    after: Optional[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Diff two fact captures into Layer-B entries (``fact:<dotted.path>``).

    Added keys are ``create``, vanished keys ``delete``, differing values
    ``update`` with both renderings kept as STRINGS. Nested mappings flatten to
    dotted paths (capped at :data:`FACT_MAX_DEPTH`), so a change deep inside
    ``network.interfaces`` is reported at the granularity it happened at.

    Comparison is by RENDERED value, which is the honest grain: fact sources
    disagree about whether a port is ``80`` or ``"80"``, and treating those as
    drift would bury real findings under serialization noise. Never raises.
    """
    previous = _flatten_facts(dict(before or {}))
    current = _flatten_facts(dict(after or {}))

    entries: List[Dict[str, Any]] = []
    for path in sorted(set(previous) | set(current)):
        address = f"{FACT_ADDRESS_PREFIX}{path}"
        if path not in previous:
            entries.append(_entry(address, "create", [_change(path, "", current[path])]))
        elif path not in current:
            entries.append(_entry(address, "delete", [_change(path, previous[path], "")]))
        elif previous[path] != current[path]:
            entries.append(
                _entry(
                    address,
                    "update",
                    [_change(path, previous[path], current[path])],
                )
            )
    return entries


# ---------------------------------------------------------------------------
# Statement shapes (named placeholders; column-explicit for positional rows)
# ---------------------------------------------------------------------------

#: Fact snapshots are written and read by exactly these two statements. The
#: ``::jsonb`` cast on the write mirrors every other JSONB insert in the repo
#: (cf. ``RECORD_RUN_PLAN_SQL`` in services/cm_runner.py): psycopg sends a
#: Python str, PostgreSQL needs to be told what it is.
_INSERT_SNAPSHOT_SQL = (
    "INSERT INTO cm_fact_snapshots (id, project_id, binding_id, cm_type, facts, "
    "captured_at) VALUES (%(id)s, %(project_id)s, %(binding_id)s, %(cm_type)s, "
    "%(facts)s::jsonb, %(captured_at)s)"
)

_LATEST_SNAPSHOT_SQL = (
    "SELECT facts, captured_at FROM cm_fact_snapshots WHERE binding_id = "
    "%(binding_id)s ORDER BY captured_at DESC LIMIT 1"
)


# ---------------------------------------------------------------------------
# Recording (contained: every fault is logged, never raised)
# ---------------------------------------------------------------------------


async def record_events_for_cm_run(
    *,
    db: Any,
    run: Mapping[str, Any],
    classification: str,
    entries: Sequence[Mapping[str, Any]],
    source: str,
) -> int:
    """Normalize ONE completed CM verify run into ``drift_events``; rows written.

    Structural twin of :func:`services.drift.events.record_events_for_scan`
    with three substitutions forced by the CM world:

    * ``workspace_id`` is the BINDING id - the CM analogue of a sandbox, i.e.
      the managed target set the run addressed. Validated with
      :data:`~services.drift.scheduler.SAFE_NAME_RE` for the same reason the
      scheduler validates one: an event row naming a target nobody vetted would
      poison every per-target read downstream.
    * ``scan_id`` is the ``cm_runs.id`` that produced the observation, which is
      what makes the idempotence guard work across Celery redeliveries.
    * the ENTRIES ARRIVE ALREADY PARSED. Layer A scrapes inside the recorder
      because its scanner owns the plan text; here the classifier ran upstream
      (and its verdict is what gets ledged), so this function only writes.

    Only a ``drift_detected`` verdict qualifies. Empty entries still write
    exactly ONE aggregate event, because a recorded verdict must never evaporate
    for lack of punctuation. Returns how many rows landed; swallows every fault.
    """
    record: Dict[str, Any] = dict(run or {})
    verdict = str(classification or "")
    if verdict != CLASSIFICATION_DRIFT_DETECTED:
        logger.debug(
            "no drift events for cm run %s: classification=%s",
            record.get("id"),
            verdict or "?",
        )
        return 0

    workspace_id = str(record.get("binding_id") or "").strip()
    if not workspace_id or not SAFE_NAME_RE.fullmatch(workspace_id):
        logger.warning("cm drift events refused unsafe binding_id %r", workspace_id)
        return 0

    if db is None:
        logger.debug("cm drift events for %s not recorded: no database adapter", workspace_id)
        return 0

    scan_id = str(record.get("id") or "").strip() or None
    # DETECTION TIME IS THE RUN'S, not ours (same invariant as Layer A).
    detected_at = _as_utc(record.get("finished_at")) or datetime.now(timezone.utc)
    created_at = datetime.now(timezone.utc)
    project_id = str(record.get("project_id") or "").strip() or None
    producer = str(source or "").strip() or UNKNOWN_SOURCE_FALLBACK
    # T1 mission D-1: the CM lane has no request and no scan summary, so the
    # tenant anchor (``projects.org_id``, migration 041) is resolved HERE, once
    # per run, through the shared adapter-based resolver. Unresolvable project
    # => NULL org: unattributed row, invisible to org readers (fail-closed).
    from db.tenant_scope import lookup_org_for_project

    org_id = await lookup_org_for_project(db, project_id) if project_id else None

    # Card P4.1 correlation (migration 059): the binding inventory that rode in
    # on ``_SELECT_RUN_SQL`` may carry a ``correlation`` snapshot written at
    # CONFIGURE time. STRICT canonicalization: only a well-formed dict of host
    # identities counts; anything else is NULL. Never invent, never required.
    inventory = record.get("inventory")
    corr = (inventory or {}).get("correlation") if isinstance(inventory, Mapping) else None
    corr = corr if isinstance(corr, Mapping) else {}
    component_id = str(corr.get("component_id") or "").strip() or None
    raw_refs = corr.get("target_refs")
    target_refs = raw_refs if isinstance(raw_refs, dict) and raw_refs else None

    written = 0
    try:
        if await _already_normalized(db, scan_id):
            logger.info("cm drift events for run %s already recorded; skipping", scan_id)
            return 0

        payloads = [
            _event_params(
                workspace_id=workspace_id,
                project_id=project_id,
                scan_id=scan_id,
                detected_at=detected_at,
                created_at=created_at,
                resource_address=entry.get("resource_address"),
                action=entry.get("action"),
                changes=entry.get("changes") or (),
                source=producer,
                advisory_only=bool(entry.get("advisory_only")),
                org_id=org_id,
                component_id=component_id,
                target_refs=target_refs,
            )
            for entry in entries
        ]
        if not payloads:
            # The aggregate floor, verbatim from Layer A: SOMETHING differs (the
            # tool said so), we simply could not attribute it. Never advisory -
            # an unexplained finding deserves at least the benefit of the doubt.
            payloads = [
                _event_params(
                    workspace_id=workspace_id,
                    project_id=project_id,
                    scan_id=scan_id,
                    detected_at=detected_at,
                    created_at=created_at,
                    resource_address=None,
                    action=None,
                    changes=(),
                    severity=DEFAULT_SEVERITY,
                    source=producer,
                    org_id=org_id,
                    component_id=component_id,
                    target_refs=target_refs,
                )
            ]

        for params in payloads:
            await _execute_write(db, _INSERT_EVENT_SQL, params)
            written += 1
    except Exception as exc:  # noqa: BLE001 - the verdict outranks its bookkeeping
        logger.warning(
            "cm drift events for %s (run %s) stopped after %s row(s): %s",
            workspace_id,
            scan_id,
            written,
            exc,
        )
        return written

    logger.info(
        "recorded %s cm drift event(s) for %s (run %s, source %s)%s",
        written,
        workspace_id,
        scan_id,
        producer,
        "" if entries else " [aggregate]",
    )
    return written


# ---------------------------------------------------------------------------
# Fact snapshots (opt-in, best effort)
# ---------------------------------------------------------------------------


def _binding_config(binding: Mapping[str, Any]) -> Dict[str, Any]:
    """Decode ``cm_bindings.config`` (JSONB, or a JSON string on some drivers)."""
    raw = (binding or {}).get("config")
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            logger.debug("cm binding config cell is not valid JSON; assuming defaults")
            return {}
        if isinstance(decoded, Mapping):
            return dict(decoded)
    return {}


def fact_tracking_enabled(binding: Mapping[str, Any]) -> bool:
    """Whether THIS binding asked for fact tracking (``config.fact_tracking``).

    Off unless explicitly on. Tracking costs a PuppetDB round trip per verify
    run and grows a table nobody pruned automatically, so it is an operator
    decision rather than a default.
    """
    tracker = _binding_config(binding).get("fact_tracking")
    if isinstance(tracker, Mapping):
        return bool(tracker.get("enabled"))
    return bool(tracker)


async def maybe_track_facts(
    *,
    db: Any,
    binding: Mapping[str, Any],
    facts: Optional[Mapping[str, Any]],
) -> int:
    """Store ONE fact capture; returns rows written (0 or 1).

    Appends rather than updates: the previous snapshot is the baseline the next
    capture diffs against, and destroying it would destroy the ability to say
    WHEN a value started drifting. Every fault is swallowed - a snapshot is a
    convenience, never a precondition for reporting drift.
    """
    record: Dict[str, Any] = dict(binding or {})
    binding_id = str(record.get("id") or record.get("binding_id") or "").strip()
    if not binding_id or not SAFE_NAME_RE.fullmatch(binding_id):
        logger.warning("fact snapshot refused unsafe binding_id %r", binding_id)
        return 0
    if not isinstance(facts, Mapping) or not facts:
        # Nothing captured is not worth a row: an EMPTY snapshot would become
        # the baseline and manufacture phantom deletions on the next compare.
        logger.debug("fact tracking skipped for %s: no facts supplied", binding_id)
        return 0
    if db is None:
        logger.debug("fact snapshot for %s not stored: no database adapter", binding_id)
        return 0

    try:
        await _execute_write(
            db,
            _INSERT_SNAPSHOT_SQL,
            {
                "id": uuid.uuid4().hex,
                "project_id": str(record.get("project_id") or "").strip() or None,
                "binding_id": binding_id,
                "cm_type": str(record.get("cm_type") or "").strip() or None,
                "facts": json.dumps(dict(facts), sort_keys=True, default=str),
                "captured_at": datetime.now(timezone.utc),
            },
        )
    except Exception as exc:  # noqa: BLE001 - bookkeeping never sinks a probe
        logger.warning("fact snapshot for %s could not be stored: %s", binding_id, exc)
        return 0
    return 1


async def latest_fact_snapshot(*, db: Any, binding_id: str) -> Optional[Mapping[str, Any]]:
    """Newest stored capture for a binding, or ``None`` (never probed / broken).

    ``None`` is a legitimate answer meaning "no baseline yet", and callers treat
    it as such: the FIRST capture establishes the baseline and reports no fact
    drift, which is the only honest thing to say about an unmeasured history.
    """
    wanted = str(binding_id or "").strip()
    if not wanted or db is None:
        return None
    try:
        runner = getattr(db, "execute_query", None) or getattr(db, "execute_command", None)
        if runner is None:
            return None
        result = runner(_LATEST_SNAPSHOT_SQL, {"binding_id": wanted})
        if hasattr(result, "__await__"):
            result = await result
        rows = _rows(result)
    except Exception as exc:  # noqa: BLE001 - absence of history is survivable
        logger.warning("fact snapshot lookup failed for %s: %s", wanted, exc)
        return None

    if not rows:
        return None
    read_row = _row_mapper(("facts", "captured_at"))
    record = read_row(rows[0])
    facts = record.get("facts")
    if isinstance(facts, (bytes, bytearray)):
        facts = facts.decode("utf-8", "replace")
    if isinstance(facts, str):
        try:
            facts = json.loads(facts)
        except (TypeError, ValueError):
            logger.warning("fact snapshot for %s holds unparsable JSON", wanted)
            return None
    if not isinstance(facts, Mapping):
        return None
    return {"facts": dict(facts), "captured_at": _as_utc(record.get("captured_at"))}


async def fetch_puppetdb_facts(
    *,
    certnames: Sequence[str],
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Current facts per node from PuppetDB, or ``None`` (feature off / fault).

    Opt-in through ``PUPPETDB_URL`` (optionally ``PUPPETDB_TOKEN``); unset means
    the caller learns nothing and continues, which is the whole design of fact
    tracking. httpx is imported LAZILY exactly as :mod:`services.gitea_client`
    does, so a deployment without it - and every unit test - keeps working.

    Any transport, HTTP or decoding fault collapses to ``None``: a facts read is
    an enhancement to a drift verdict that already exists.
    """
    url = str(os.getenv(PUPPETDB_URL_ENV) or "").strip().rstrip("/")
    names = [str(name).strip() for name in (certnames or ()) if str(name).strip()]
    if not url or not names:
        logger.debug("puppetdb fact fetch skipped: url=%s nodes=%s", bool(url), len(names))
        return None

    try:
        import httpx  # lazy: optional dependency, same habit as services.gitea_client
    except Exception:  # noqa: BLE001 - a missing dependency degrades, never crashes
        logger.warning("httpx unavailable - puppetdb fact tracking disabled")
        return None

    query = json.dumps(["and", ["deprecated", False], ["in", "certname", names]])
    headers = {"Accept": "application/json"}
    token = str(os.getenv(PUPPETDB_TOKEN_ENV) or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        async with httpx.AsyncClient(timeout=PUPPETDB_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{url}/v1/facts",
                params={"query": query},
                headers=headers,
            )
            if response.status_code >= 400:
                logger.warning("puppetdb returned HTTP %s", response.status_code)
                return None
            payload = response.json()
    except Exception as exc:  # noqa: BLE001 - network faults are expected weather
        logger.warning("puppetdb fact fetch failed: %s", type(exc).__name__)
        return None

    facts_by_node: Dict[str, Dict[str, Any]] = {}
    if not isinstance(payload, list):
        logger.warning("puppetdb replied with unexpected payload shape")
        return None
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        certname = str(item.get("certname") or "").strip()
        name = item.get("name")
        if not certname or name is None:
            continue
        facts_by_node.setdefault(certname, {})[str(name)] = item.get("value")
    return facts_by_node


# ---------------------------------------------------------------------------
# Orchestrator (the single seam cm_runner calls)
# ---------------------------------------------------------------------------


def _certnames_from_inventory(inventory: Any) -> List[str]:
    """Node names a PuppetDB query can actually answer for.

    Reuses :func:`services.cm_runner.normalize_hosts` rather than reimplementing
    inventory tolerance: the binding's inventory is operator-authored YAML that
    already has ONE agreed-upon flattening, and a second parser would eventually
    disagree with the first about which hosts exist.
    """
    try:
        from services.cm_runner import normalize_hosts  # lazy: avoids an import cycle

        return [
            str(host.get("hostname") or "").strip()
            for host in normalize_hosts(inventory)
            if str(host.get("hostname") or "").strip()
        ]
    except Exception as exc:  # noqa: BLE001 - fact sourcing is optional garnish
        logger.debug("could not read certnames from binding inventory: %s", exc)
        return []


async def _collect_facts(
    *,
    binding: Mapping[str, Any],
    supplied: Optional[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    """Today's facts: the caller's, or fetched from PuppetDB when allowed to."""
    if isinstance(supplied, Mapping) and supplied:
        return supplied
    if str(binding.get("cm_type") or "").strip().lower() != SOURCE_PUPPET:
        return None
    fetched = await fetch_puppetdb_facts(
        certnames=_certnames_from_inventory(binding.get("inventory"))
    )
    if not fetched:
        return None
    # One node's facts are the common case; merging several would compare apples
    # against oranges (forty nodes rarely agree on a package version).
    if len(fetched) == 1:
        return next(iter(fetched.values()))
    logger.debug("puppetdb returned %s nodes; fact delta needs exactly one", len(fetched))
    return None


async def normalize_completed_verify_run(
    *,
    db: Any,
    run_row: Mapping[str, Any],
    facts: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify a COMPLETED verify run, ledger it, and normalize its events.

    The one function :func:`services.cm_runner.execute_cm_run` calls. Ordering
    matters and is deliberate:

    1. classify (pure, cannot fail);
    2. write the LEDGER row - ``drift_scans`` with ``layer='b'`` and
       ``tool=<cm_type>``, which is what makes cadence arithmetic work for CM
       probes exactly as it does for sandboxes;
    3. optionally fold fact deltas in and remember today's facts;
    4. write the EVENTS.

    Step 2 failing does NOT stop steps 3-4: the ledger is memory, the events are
    the product. Conversely a step-4 explosion is caught here too, because the
    CALLER is a run executor whose own verdict has already been persisted.

    Returns ``{"classification", "events_written", "ledger"}`` (zeros on any
    surprise) and NEVER raises.
    """
    record: Dict[str, Any] = dict(run_row or {})
    outcome: Dict[str, Any] = {"classification": "", "events_written": 0, "ledger": False}

    try:
        cm_type = str(record.get("cm_type") or "").strip().lower()
        source = SOURCE_BY_CM_TYPE.get(cm_type)
        if source is None:
            logger.info("cm drift normalization skipped: unknown cm_type %r", cm_type or "?")
            return outcome

        classifier = CLASSIFY_BY_SOURCE.get(source)
        if classifier is None:  # pragma: no cover - the two maps are edited together
            logger.warning("cm drift normalization skipped: no classifier for %r", source)
            return outcome

        classification, entries = classifier(record.get("log_tail"))
        outcome["classification"] = classification

        binding_id = str(record.get("binding_id") or "").strip()
        project_id = str(record.get("project_id") or "").strip() or None
        run_id = str(record.get("id") or "").strip() or None
        finished_at = _as_utc(record.get("finished_at")) or datetime.now(timezone.utc)
        started_at = _as_utc(record.get("started_at")) or finished_at
        try:
            exit_code = int(record.get("exit_code"))
        except (TypeError, ValueError):
            exit_code = -1

        persisted = await _persist_scan(
            db=db,
            workspace_id=binding_id,
            project_id=project_id,
            classification=classification,
            exit_code=exit_code,
            started_at=started_at,
            finished_at=finished_at,
            scan_id=run_id,
            layer=SCAN_LAYER_B,
            tool=cm_type,
        )
        outcome["ledger"] = bool(persisted)

        binding: Dict[str, Any] = {
            "id": binding_id,
            "project_id": project_id,
            "cm_type": cm_type,
            "inventory": record.get("inventory") or {},
            "config": record.get("config") or {},
        }
        if fact_tracking_enabled(binding):
            current = await _collect_facts(binding=binding, supplied=facts)
            if current is not None:
                previous = await latest_fact_snapshot(db=db, binding_id=binding_id)
                if previous is None:
                    # FIRST-EVER CAPTURE ESTABLISHES THE BASELINE, it does not
                    # report drift: diffing against an imaginary empty history
                    # would file every single fact as newly created.
                    folded: List[Dict[str, Any]] = []
                else:
                    folded = compute_fact_delta(previous.get("facts") or {}, current)
                if folded:
                    entries = [*entries, *folded]
                await maybe_track_facts(db=db, binding=binding, facts=current)

        outcome["events_written"] = await record_events_for_cm_run(
            db=db,
            run=record,
            classification=classification,
            entries=entries,
            source=source,
        )

        # F2.8: same alarm as Layer A, aimed at the run's own subjects. The events
        # were written under ``binding_id`` as their workspace (see the ledger write
        # above), so the alert is scoped identically - an alert about a different
        # scope than the findings it describes would be misleading. Contained in its
        # OWN try/except: the outer handler RESETS ``outcome`` to zeros, so letting a
        # notification fault escape here would discard the events-written count that
        # already happened.
        if outcome["events_written"]:
            try:
                from services.drift.notifier import (
                    dispatch_drift_alerts,
                    fetch_events_for_scan,
                )

                alert_outcome = await dispatch_drift_alerts(
                    db,
                    workspace_id=binding_id,
                    project_id=project_id,
                    events=await fetch_events_for_scan(db, run_id),
                )
                logger.info(
                    "cm drift alerts for run %s: dispatched=%s reason=%s",
                    record.get("id"),
                    alert_outcome.get("dispatched"),
                    alert_outcome.get("reason"),
                )
            except Exception as exc:  # noqa: BLE001 - the verdict outranks its alarm
                logger.warning(
                    "cm drift alert dispatch failed for run %s: %s", record.get("id"), exc
                )
    except Exception as exc:  # noqa: BLE001 - the verdict outranks its bookkeeping
        logger.warning(
            "cm drift normalization failed for run %s: %s", record.get("id"), exc
        )
        return {"classification": "", "events_written": 0, "ledger": False}

    logger.info(
        "cm drift normalized run %s: classification=%s events=%s ledger=%s",
        record.get("id"),
        outcome.get("classification"),
        outcome.get("events_written"),
        outcome.get("ledger"),
    )
    return outcome
