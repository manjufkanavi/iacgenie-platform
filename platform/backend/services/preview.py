# SPDX-License-Identifier: MPL-2.0
"""Uniform preview specifications + fidelity badges (EVOLUTION-PLAN F1.4).

ANSWERING "WHAT CAN I SEE BEFORE I LEAP?" IN ONE PLACE
------------------------------------------------------
Before F1.4 the platform offered two disconnected "look before you leap"
affordances: the generic ``POST /api/cm/{pid}/dry-run`` (one look-only vector
per tool) and the tofu plan artefact API (``routers.tofu.get_plan``). Neither
answered the question an operator actually asks - **"for THIS project/tool,
what preview exists, how trustworthy is it, and what did it report?"** - and
the UI had no badge data to render.

This module is the SINGLE mapping table: one :class:`PreviewMechanism` per
preview flavour, each stamped with an HONEST fidelity tier. The taxonomy is
deliberately conservative - a badge is a claim about epistemics, and inflating
one would be a lie with blast radius:

=====================  ==============================================================
``tofu plan``          AUTHORITATIVE - the plan IS the solver's own output.
``ansible-playbook``   GOOD - ``--check --diff`` simulates against the real targets.
  ``--check --diff``
``chef-client``        ADVISORY - chef has NO true noop: why-run does not emulate
  ``--why-run``           every provider/resource, so outcomes are indicative only.
``inspec exec``        AUTHORITATIVE for what it proves (profile health /
                       post-converge state) - but PRE-converge it is NOT a change
                       prediction, and its caveat says exactly that.
``bolt plan run``      GOOD - ``--noop`` evaluates the plan against real nodes.
  ``--noop``
``facter --json``      ADVISORY ENRICHMENT - node facts (PuppetDB-style context)
                       feed noop predictions; they never predict changes themselves.
=====================  ==============================================================

WHY CHEF GETS AN ADMONITION INSTEAD OF A SIMULATION
---------------------------------------------------
Every other supported tool ships a sanctioned look-only mode. Chef does not:
``chef-client --why-run`` skips whole categories of providers (custom resources
especially), and a green why-run has repeatedly been mistaken for "the apply
will be clean". The honest substitutes are therefore labelled as such -
why-run is ADVISORY, inspec is a VERIFICATION badge - and the router echoes
the caveat on every advisory response. No exit code ever upgrades a tier.

HOUSE DISCIPLINES (verbatim from :mod:`services.cm_runner`)
-----------------------------------------------------------
* PURE STDLIB - no FastAPI, no SQLAlchemy: the tables import anywhere the
  runner does, including inside workers and unit tests with no drivers.
* Default argv vectors are PRE-VALIDATED AT IMPORT TIME against
  :data:`services.cm_runner.ARVG_ALLOWLIST` equivalents (here: the real
  :func:`services.cm_runner.validate_argv`), so a typo in this table crashes
  the import instead of surfacing as an exotic exec error in a container.
* Override vectors flow through the SAME allowlist validator - the program
  that runs is always one the pinned runner image ships.
* Parsers are TOLERANT and never invent numbers: unparsable output yields
  ``{"parsed": false}``, which the UI renders as "raw output only".
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from services import cm_runner
from services.cm_runner import SUPPORTED_CM_TYPES, CmArgvRejected

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fidelity taxonomy
# ---------------------------------------------------------------------------

#: Closed vocabulary of trust tiers. Ordered MOST to LEAST trustworthy so any
#: consumer that sorts by index sorts by honesty.
FIDELITY_TIERS = ("authoritative", "good", "advisory")

#: Presentation metadata per tier - the exact blob the UI binds to a badge.
#: ``color_hint`` is a SEMANTIC token (green/blue/amber), never a CSS value:
#: the frontend owns the palette, this module owns the meaning.
BADGE_META: Dict[str, Dict[str, str]] = {
    "authoritative": {
        "label": "Authoritative",
        "color_hint": "green",
        "blurb": "Reports reflect the real planned/applied state.",
    },
    "good": {
        "label": "Good",
        "color_hint": "blue",
        "blurb": "Simulated against real targets; high confidence.",
    },
    "advisory": {
        "label": "Advisory",
        "color_hint": "amber",
        "blurb": "Partial simulation or context only - do not treat as ground truth.",
    },
}

#: Roles a mechanism may play. ``prediction`` answers "what WILL change?",
#: ``verification`` answers "is the current state healthy?", ``enrichment``
#: supplies CONTEXT that improves a prediction without making one.
_PRESENCE_ROLES = ("prediction", "verification", "enrichment")

#: The tofu plan is DELEGATED, never re-implemented: its spec entry is
#: pointer-shaped and the router redirects to the tofu session pipeline.
TOFU_PLAN_MECHANISM_ID = "tofu_plan"
TOFU_PLAN_DELEGATE_TEMPLATE = "/api/tofu/sessions/{session_id}/plan"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class PreviewUnknownMechanism(ValueError):
    """A mechanism id outside :data:`PREVIEW_MECHANISMS` was requested."""


class PreviewParseUnavailable(Exception):
    """Internal signal: no parser exists for this mechanism/output combination.

    Raised nowhere in normal flow - :func:`parse_preview_output` converts it
    into the honest ``{"parsed": False}`` payload. Kept public so future
    callers can distinguish "no parser" from "parser choked".
    """


# ---------------------------------------------------------------------------
# The mechanism table
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreviewMechanism:
    """One named preview flavour: what runs, and how much to believe it.

    Frozen on purpose - the table is consulted while requests are in flight
    and a mutable registry would let a late import rewrite what a badge meant.
    """

    #: Stable key used by the API (``body.mechanism``) and ``cm_runs.mechanism``.
    id: str
    #: Owning configuration manager; must equal the binding's ``cm_type``.
    tool: str
    #: Default argv vector (workspace-relative). Validated through
    #: :func:`services.cm_runner.validate_argv` at import time. EMPTY for
    #: delegated mechanisms (``tofu_plan``) - nothing is spawned here.
    argv: Tuple[str, ...]
    #: Tier key into :data:`BADGE_META` / :data:`FIDELITY_TIERS`.
    fidelity: str
    #: Tooltip text; REQUIRED for advisory tiers (contract asserted at import).
    caveat: Optional[str]
    #: ``prediction`` | ``verification`` | ``enrichment``.
    role: str


CHEF_WHY_RUN_CAVEAT = (
    "Chef why-run does not emulate every provider; outcomes are indicative, "
    "not guaranteed."
)
CHEF_INSPEC_CAVEAT = (
    "Proves profile health / post-converge state; pre-converge it is NOT a "
    "change prediction."
)
PUPPET_FACTS_CAVEAT = (
    "Node facts (PuppetDB-style context) enrich noop predictions; they never "
    "predict changes themselves."
)

#: Keyed by mechanism id. Order of declaration is irrelevant; the API-facing
#: order lives in :data:`MECHANISMS_BY_TOOL`.
PREVIEW_MECHANISMS: Dict[str, PreviewMechanism] = {
    "tofu_plan": PreviewMechanism(
        id="tofu_plan",
        tool="tofu",
        argv=(),  # delegated: the tofu session pipeline OWNS plan generation
        fidelity="authoritative",
        caveat=None,
        role="prediction",
    ),
    "ansible_check_diff": PreviewMechanism(
        id="ansible_check_diff",
        tool="ansible",
        argv=("ansible-playbook", "site.yml", "-i", "inventory.ini", "--check", "--diff"),
        fidelity="good",
        caveat=None,
        role="prediction",
    ),
    "chef_why_run": PreviewMechanism(
        id="chef_why_run",
        tool="chef",
        argv=("chef-client", "--once", "--why-run", "--json-attributes", "attributes.json"),
        fidelity="advisory",
        caveat=CHEF_WHY_RUN_CAVEAT,
        role="prediction",
    ),
    "chef_inspec_verify": PreviewMechanism(
        id="chef_inspec_verify",
        tool="chef",
        argv=("inspec", "exec", "profiles"),
        fidelity="authoritative",
        caveat=CHEF_INSPEC_CAVEAT,
        role="verification",
    ),
    "puppet_bolt_noop": PreviewMechanism(
        id="puppet_bolt_noop",
        tool="puppet",
        argv=("bolt", "plan", "run", "iacgenie_configure", "--noop"),
        fidelity="good",
        caveat=None,
        role="prediction",
    ),
    "puppet_facts": PreviewMechanism(
        id="puppet_facts",
        tool="puppet",
        argv=("facter", "--json"),
        fidelity="advisory",
        caveat=PUPPET_FACTS_CAVEAT,
        role="enrichment",
    ),
}

#: tool -> ordered mechanism ids (predictions first, enrichment/context last).
MECHANISMS_BY_TOOL: Dict[str, List[str]] = {
    "ansible": ["ansible_check_diff"],
    "chef": ["chef_why_run", "chef_inspec_verify"],
    "puppet": ["puppet_bolt_noop", "puppet_facts"],
}


def _assert_table_integrity() -> None:
    """FAIL FAST when the table lies - enforced at import, not at request time.

    Three contracts, each cheap to check once and expensive to rediscover in
    production: every runnable default vector must survive the runner's own
    argv allowlist; every tier/role must belong to its closed vocabulary; and
    every advisory mechanism must carry a non-empty caveat (an unlabeled
    partial simulation is exactly the dishonesty this module exists to stop).
    """
    for mechanism in PREVIEW_MECHANISMS.values():
        if mechanism.fidelity not in FIDELITY_TIERS:
            raise RuntimeError(
                f"preview mechanism {mechanism.id!r} declares fidelity "
                f"{mechanism.fidelity!r}; expected one of {FIDELITY_TIERS}"
            )
        if mechanism.role not in _PRESENCE_ROLES:
            raise RuntimeError(
                f"preview mechanism {mechanism.id!r} declares role "
                f"{mechanism.role!r}; expected one of {_PRESENCE_ROLES}"
            )
        if mechanism.fidelity == "advisory" and not (mechanism.caveat or "").strip():
            raise RuntimeError(
                f"advisory preview mechanism {mechanism.id!r} MUST carry a caveat"
            )
        if not mechanism.argv:
            # Delegated mechanisms spawn nothing HERE; skip the allowlist probe.
            continue
        try:
            cm_runner.validate_argv(mechanism.tool, list(mechanism.argv))
        except CmArgvRejected as exc:
            raise RuntimeError(
                f"default argv of preview mechanism {mechanism.id!r} violates "
                f"the {mechanism.tool} allowlist: {exc}"
            ) from exc
    for tool, mechanism_ids in MECHANISMS_BY_TOOL.items():
        for mechanism_id in mechanism_ids:
            mechanism = PREVIEW_MECHANISMS.get(mechanism_id)
            if mechanism is None:
                raise RuntimeError(
                    f"MECHANISMS_BY_TOOL[{tool!r}] references unknown mechanism "
                    f"{mechanism_id!r}"
                )
            if mechanism.tool != tool:
                raise RuntimeError(
                    f"mechanism {mechanism_id!r} is filed under {tool!r} but "
                    f"belongs to {mechanism.tool!r}"
                )


_assert_table_integrity()


# ---------------------------------------------------------------------------
# Table access
# ---------------------------------------------------------------------------


def get_mechanism(mechanism_id: str) -> PreviewMechanism:
    """Look one mechanism up; unknown ids raise :class:`PreviewUnknownMechanism`.

    Subclasses :class:`ValueError` so generic validation handlers still catch
    it, while callers that care about the distinction can.
    """
    key = str(mechanism_id or "").strip()
    mechanism = PREVIEW_MECHANISMS.get(key)
    if mechanism is None:
        raise PreviewUnknownMechanism(
            f"unknown preview mechanism {mechanism_id!r}; known mechanisms: "
            f"{', '.join(sorted(PREVIEW_MECHANISMS))}"
        )
    return mechanism


def mechanisms_for_tool(tool: str) -> List[PreviewMechanism]:
    """Ordered mechanisms a binding of ``tool`` may preview."""
    key = str(tool or "").strip().lower()
    return [PREVIEW_MECHANISMS[m] for m in MECHANISMS_BY_TOOL.get(key, [])]


def _fidelity_blob(tier: str) -> Dict[str, Any]:
    """``BADGE_META[tier]`` plus the tier key itself - one self-describing blob."""
    meta = BADGE_META[tier]
    return {"tier": tier, "label": meta["label"], "color_hint": meta["color_hint"], "blurb": meta["blurb"]}


def fidelity_badge(mechanism_id: str) -> Dict[str, Any]:
    """The exact badge payload the UI binds to: tier + presentation + caveat.

    Advisory tiers ALWAYS carry their ``caveat`` here - consumers get the
    disclaimer in the same object as the colour, so forgetting to render it is
    harder to do quietly.
    """
    mechanism = get_mechanism(mechanism_id)
    blob = _fidelity_blob(mechanism.fidelity)
    blob["caveat"] = mechanism.caveat
    return blob


def spec_matrix(cm_tool: Optional[str], bindings: Optional[Sequence[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    """Per-project view: which previews exist HERE, and what they claim.

    The ``tofu_plan`` pointer is ALWAYS present (plans live in the tofu
    pipeline regardless of the configuration manager), followed by the
    mechanisms of every ENABLED binding's ``cm_type``. When no enabled binding
    exists yet, the project's chosen ``cm_tool`` (migration 019) stands in, so
    a freshly-configured project still sees its menu.

    Each entry::

        {"mechanism_id", "tool", "fidelity": {...BADGE_META + tier}, "caveat",
         "role", "executable": bool, "binding_ids": [...],
         "cli_available": bool | None, "cli_gap": str | None}

    ``executable`` is False ONLY for delegated mechanisms (``tofu_plan``),
    whose entry additionally carries the ``delegate`` pointer. Disabled
    bindings contribute nothing - a paused binding previews nothing.

    ``cli_available`` reports whether the PINNED RUNNER IMAGE actually bundles
    the mechanism's program (``None`` for delegated mechanisms, which spawn
    nothing here); ``cli_gap`` is the actionable note explaining an absent CLI,
    ``None`` whenever the program is available or the mechanism is delegated.
    """
    enabled_types: Dict[str, List[str]] = {}
    for binding in bindings or ():
        if not isinstance(binding, Mapping):
            continue
        if not binding.get("enabled", True):
            continue
        tool = str(binding.get("cm_type") or "").strip().lower()
        if tool not in MECHANISMS_BY_TOOL:
            continue
        binding_id = binding.get("id") or binding.get("binding_id")
        bucket = enabled_types.setdefault(tool, [])
        if binding_id and str(binding_id) not in bucket:
            bucket.append(str(binding_id))

    if not enabled_types:
        fallback = str(cm_tool or "").strip().lower()
        if fallback in MECHANISMS_BY_TOOL:
            enabled_types[fallback] = []

    entries: List[Dict[str, Any]] = []
    tofu = PREVIEW_MECHANISMS[TOFU_PLAN_MECHANISM_ID]
    entries.append(_matrix_entry(tofu, []))
    for tool in SUPPORTED_CM_TYPES:  # deterministic order, never dict luck
        if tool not in enabled_types:
            continue
        for mechanism in mechanisms_for_tool(tool):
            entries.append(_matrix_entry(mechanism, enabled_types[tool]))
    return entries


def _cli_gap_message(tool: str, program: str) -> str:
    """Operator-grade wording for one missing CLI (shared by both doors).

    Names the program AND the tool, states plainly that the pinned image does
    not carry it, and offers the two things an operator can actually do. Chef
    additionally gets the licence pointer, because there the absence is a
    deliberate licensing/upstream decision rather than a packaging oversight.
    """
    advice = (
        "supply a licensed CLI through the operator-managed BYO channel "
        "(mounted artefact / Chef Workstation - see "
        "infra/runner-images/cm-chef/LICENSE-README.md «The CLI gap»)"
        if str(tool).strip().lower() == "chef"
        else "adjust the binding's argv to a program the image ships, or refresh "
        "the runner image pin"
    )
    return (
        f"'{program}' is not bundled in the pinned {tool} runner image, so this "
        f"preview cannot be executed here. Either {advice}, or accept that this "
        f"mechanism is unavailable on the current pin."
    )


def cli_gap_note(mechanism: PreviewMechanism) -> Optional[str]:
    """Actionable note when the mechanism's program is not bundled; else None.

    Answers the question a badge alone cannot: "may I even RUN this preview on
    the pinned image?" Delegated mechanisms (empty argv) and tools outside
    :data:`services.cm_runner.IMAGE_BUNDLED_PROGRAMS` yield ``None`` - silence
    is correct wherever we hold no empirical knowledge.
    """
    missing = cm_runner.missing_cli_program(mechanism.tool, list(mechanism.argv))
    return None if missing is None else _cli_gap_message(mechanism.tool, missing)


def _matrix_entry(mechanism: PreviewMechanism, binding_ids: Sequence[str]) -> Dict[str, Any]:
    # ONE lookup feeds BOTH new keys: asking twice risks answering differently
    # if the manifest ever mutates underneath us mid-request.
    missing_program = cm_runner.missing_cli_program(mechanism.tool, list(mechanism.argv))
    entry: Dict[str, Any] = {
        "mechanism_id": mechanism.id,
        "tool": mechanism.tool,
        "fidelity": _fidelity_blob(mechanism.fidelity),
        "caveat": mechanism.caveat,
        "role": mechanism.role,
        "executable": bool(mechanism.argv),
        "binding_ids": list(binding_ids),
        # None = "we spawn nothing here" (delegated); otherwise a real verdict.
        "cli_available": None if not mechanism.argv else missing_program is None,
        "cli_gap": (
            None if missing_program is None else _cli_gap_message(mechanism.tool, missing_program)
        ),
    }
    if not mechanism.argv:
        # Pointer-shaped: the API delegates rather than executing.
        entry["delegate"] = TOFU_PLAN_DELEGATE_TEMPLATE
    return entry


# ---------------------------------------------------------------------------
# argv construction
# ---------------------------------------------------------------------------


def build_preview_argv(
    cm_type: str,
    mechanism_id: str,
    override_argv: Optional[Sequence[Any]],
) -> List[str]:
    """Argument vector for one preview run, relative to the rendered workspace.

    Default path returns the mechanism's vetted vector. The override path
    (``config.argv``) flows through :func:`services.cm_runner.validate_argv`
    UNMODIFIED - a rejected vector raises :class:`CmArgvRejected` exactly like
    every other argv door in this subsystem.
    """
    mechanism = get_mechanism(mechanism_id)
    tool = str(cm_type or "").strip().lower()
    if mechanism.tool != tool:
        raise ValueError(
            f"mechanism {mechanism.id!r} previews {mechanism.tool!r}, not {cm_type!r}"
        )
    if not mechanism.argv:
        raise ValueError(
            f"mechanism {mechanism.id!r} is delegated to the tofu plan API; "
            "it has no runnable argv"
        )
    if override_argv is None:
        return list(mechanism.argv)
    return cm_runner.validate_argv(tool, override_argv)


# ---------------------------------------------------------------------------
# Output parsing (TOLERANT - never invent numbers)
# ---------------------------------------------------------------------------

#: Ansible PLAY RECAP counter pairs (``ok=3 changed=1 ...``).
_ANSIBLE_COUNTER = re.compile(r"\b(ok|changed|unreachable|failed|skipped|rescued)=(\d+)")

#: Evidence that --diff actually printed changes (task headers or diff hunks).
_ANSIBLE_CHANGE_EVIDENCE = re.compile(r"(?mi)^\s*(diff\s+(?:before|after):|changed:)")

#: A why-run verdict line (case-insensitive substring is the honest signal).
_WHY_RUN_MARKER = re.compile(r"why-run", re.IGNORECASE)

#: inspec summary anchors: ">> Test Summary:" style lines.
_INSPEC_SUMMARY_ANCHOR = re.compile(r"^\s*>{2,}\s*Test Summary:")
_INSPEC_PASSED = re.compile(r"(\d+)\s+passed")
_INSPEC_FAILED = re.compile(r"(\d+)\s+failed")
_INSPEC_SKIPPED = re.compile(r"(\d+)\s+skipped")

#: Bolt text/JSON signals.
_BOLT_JSON_STATUS = re.compile(r'"status"\s*:\s*"(success|failure)"', re.IGNORECASE)
_BOLT_SUCCESSFUL_ON = re.compile(r"(?im)^\s*successful on\s+(\d+)\s+node")
_BOLT_FAILED_ON = re.compile(r"(?im)^\s*failed on\s+(\d+)\s+node")
_NOOP_MARKER = re.compile(r"noop", re.IGNORECASE)


def _parse_ansible_check_diff(text: str) -> Dict[str, Any]:
    """Scrape PLAY RECAP blocks (multi-play aware: counters ACCUMULATE)."""
    totals = {"ok": 0, "changed": 0, "unreachable": 0, "failed": 0, "skipped": 0, "rescued": 0}
    seen_recap = False
    for line in text.splitlines():
        if "ok=" not in line or ":" not in line:
            continue
        pairs = dict(_ANSIBLE_COUNTER.findall(line))
        if "ok" not in pairs:
            continue
        seen_recap = True
        for key in totals:
            if key in pairs:
                totals[key] += int(pairs[key])
    if not seen_recap:
        return {"parsed": False}
    return {
        "recap": totals,
        "changes_listed": bool(_ANSIBLE_CHANGE_EVIDENCE.search(text)),
        "parsed": True,
    }


def _parse_chef_why_run(text: str) -> Dict[str, Any]:
    """Count why-run verdict lines - a HEURISTIC, and reported as one.

    chef-client's why-run chatter is not a stable grammar; counting the lines
    that announce why-run decisions is honest, parsing them deeply would be
    fiction. ZERO hits means "nothing recognisable" - reported as the generic
    defeat payload rather than a ``why_run_lines: 0`` that could be misread
    as "zero changes planned".
    """
    hits = sum(1 for line in text.splitlines() if _WHY_RUN_MARKER.search(line))
    if hits == 0:
        return {"parsed": False}
    return {"why_run_lines": hits, "parsed": True}


def _parse_chef_inspec_verify(text: str) -> Dict[str, Any]:
    """Read the ``>> Test Summary:`` line (bold-markup tolerant)."""
    summary_line = ""
    for line in text.splitlines():
        if _INSPEC_SUMMARY_ANCHOR.match(line):
            summary_line = line
            break
    if not summary_line:
        return {"parsed": False}
    passed = _INSPEC_PASSED.search(summary_line)
    failed = _INSPEC_FAILED.search(summary_line)
    if not passed or not failed:
        return {"parsed": False}
    skipped = _INSPEC_SKIPPED.search(summary_line)
    return {
        "passed": int(passed.group(1)),
        "failed": int(failed.group(1)),
        "skipped": int(skipped.group(1)) if skipped else 0,
        "parsed": True,
    }


def _parse_puppet_bolt_noop(text: str) -> Dict[str, Any]:
    """Mix of bolt JSON event statuses and its human-readable tally lines."""
    events_success = 0
    events_failure = 0
    signals = 0
    for match in _BOLT_JSON_STATUS.finditer(text):
        signals += 1
        if match.group(1).lower() == "success":
            events_success += 1
        else:
            events_failure += 1
    for match in _BOLT_SUCCESSFUL_ON.finditer(text):
        events_success += int(match.group(1))
        signals += 1
    for match in _BOLT_FAILED_ON.finditer(text):
        events_failure += int(match.group(1))
        signals += 1
    noop_markers = sum(1 for line in text.splitlines() if _NOOP_MARKER.search(line))
    if signals == 0 and noop_markers == 0:
        return {"parsed": False}
    return {
        "events_success": events_success,
        "events_failure": events_failure,
        "noop_markers": noop_markers,
        "parsed": True,
    }


def _parse_puppet_facts(text: str) -> Dict[str, Any]:
    """``facter --json`` is a single JSON object; anything else is not facts."""
    stripped = text.strip()
    if not stripped.startswith("{"):
        return {"parsed": False}
    try:
        data = json.loads(stripped)
    except ValueError:
        return {"parsed": False}
    if not isinstance(data, dict):
        return {"parsed": False}
    certnames = data.get("certnames")
    return {
        "fact_count": len(data),
        "certnames": [str(item) for item in certnames] if isinstance(certnames, list) else [],
        "parsed": True,
    }


#: mechanism id -> parser. Mechanisms WITHOUT an entry (delegated tofu_plan)
#: legitimately have no parser: nothing ran here to parse.
_PARSERS: Dict[str, Callable[[str], Dict[str, Any]]] = {
    "ansible_check_diff": _parse_ansible_check_diff,
    "chef_why_run": _parse_chef_why_run,
    "chef_inspec_verify": _parse_chef_inspec_verify,
    "puppet_bolt_noop": _parse_puppet_bolt_noop,
    "puppet_facts": _parse_puppet_facts,
}


def parse_preview_output(cm_type: str, mechanism_id: str, output_text: str) -> Dict[str, Any]:
    """Turn raw runner output into a tool-specific summary - or admit defeat.

    The contract with the UI: a summary either contains NUMBERS OBSERVED IN
    THE OUTPUT or ``{"parsed": False}``. Never an estimate, never a zero that
    was guessed. Parsing failures are ordinary events (crashed tools print
    tracebacks), logged at debug and answered honestly.
    """
    mechanism = get_mechanism(mechanism_id)
    parser = _PARSERS.get(mechanism.id)
    if parser is None or mechanism.tool != str(cm_type or "").strip().lower():
        return {"parsed": False}
    try:
        summary = parser(str(output_text or ""))
    except Exception as exc:  # noqa: BLE001 - a choking parser is a soft failure
        logger.debug("preview parser for %s choked: %s", mechanism.id, exc)
        return {"parsed": False}
    if not isinstance(summary, dict) or not summary:
        return {"parsed": False}
    return summary
