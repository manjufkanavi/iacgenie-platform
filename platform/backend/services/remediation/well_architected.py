# SPDX-License-Identifier: MPL-2.0
"""Retrieval over a Well-Architected excerpt corpus (EVOLUTION-PLAN F7.3).

WHY RETRIEVAL RATHER THAN "JUST PROMPT IT"
------------------------------------------
The drafting agent is told to propose the minimal converging change. Left to its
own priors, "minimal" drifts toward whatever the training corpus likes - and a
reviewer cannot argue with a suggestion whose justification was never stated.
Feeding a SMALL, CURATED set of framework excerpts alongside the diff request
gives the proposal citable grounding and gives the reviewer something to check
against. Selection is deliberately dumb (token overlap + pillar spread): the
interesting intelligence belongs in the gates (F7.4-F7.7), not in a fuzzy
matcher that no operator can predict.

PROVENANCE IS THE POINT
-----------------------
``SEED_SOURCE`` says exactly what the bundled corpus is: a hand-curated digest
of publicly documented AWS Well-Architected guidance, shipped with the platform.
It is NOT fetched from AWS, NOT versioned against the published framework, and
NOT exhaustive. Corpora dropped into ``WA_EXCERPTS_DIRS`` are labelled with
their file of origin so a site-specific standard is never mistaken for the
vendor's own words. Nothing here may be presented to a user as a live lookup.

Extension point, clearly bounded
--------------------------------
``WA_EXCERPTS_DIRS`` is colon-separated and searched for ``*.json`` files holding
an array of the same shape as the bundle. Malformed files are SKIPPED WITH A
WARNING rather than aborting the section: one bad operator file must not blind
the agent, and silently absorbing it would be worse than either extreme.
"""

from __future__ import annotations

import json
import logging
import os
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

#: Bundled corpus, shipped inside the package (never downloaded at runtime).
SEED_CORPUS_PATH = Path(__file__).resolve().parent / "data" / "well_architected_seed.json"

#: Environment variable naming EXTRA excerpt directories (colon-separated).
EXTRA_DIRS_ENV = "WA_EXCERPTS_DIRS"

#: Provenance stamp for bundled rows. Deliberately verbose: this string reaches
#: the prompt and, eventually, a human reading why the agent said what it said.
SEED_SOURCE = "AWS Well-Architected Framework — bundled seed excerpt"

#: Label prefix for operator-supplied corpora (followed by the file name).
EXTERNAL_SOURCE_PREFIX = "Local Well-Architected corpus:"

#: Fields every usable excerpt must carry. Anything thinner cannot be cited.
REQUIRED_FIELDS = ("id", "pillar", "title", "guidance")

#: How many excerpts one drafting run is handed. More is not better: the prompt
#: budget competes with the actual repository files, and unread citations are
#: noise dressed as evidence.
DEFAULT_LIMIT = 6

#: Hard ceiling on ``limit`` - a defensive clamp, not a tuning knob.
MAX_LIMIT = 24

#: Weighting of token sources when scoring relevance. Topic tags are the
#: curator's own keywords and outrank incidental vocabulary in prose.
TOPIC_WEIGHT = 3
TITLE_WEIGHT = 2
GUIDANCE_WEIGHT = 1


# ---------------------------------------------------------------------------
# Tokenisation / normalization
# ---------------------------------------------------------------------------


def _tokens(*values: Any) -> set:
    """Lowercase alphanumeric tokens from strings/lists, splitting punctuation.

    Hyphens and underscores are separators, so the topic tag ``security-group``
    matches an excerpt tagged ``security_groups`` and prose mentioning
    "security group". Keeping the JOINED form too would help phrases like
    "least privilege" survive stemming, which is why multi-word titles also
    contribute their underscore-free concatenation.
    """
    tokens: set = set()
    flattened: List[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, (list, tuple, set)):
            flattened.extend(str(item) for item in value)
        else:
            flattened.append(str(value))
    for raw in flattened:
        chunk = "".join(ch if ch.isalnum() else " " for ch in raw.lower()).split()
        tokens.update(chunk)
        glued = "".join(chunk)
        if glued:
            tokens.add(glued)
    return tokens


def _normalize(raw: Any, *, source: str, identifier: str) -> Optional[Dict[str, Any]]:
    """Coerce one corpus row into the excerpt shape, or reject it honestly."""
    if not isinstance(raw, Mapping):
        return None
    excerpt = {field: raw.get(field) for field in REQUIRED_FIELDS}
    if not all(str(excerpt[field] or "").strip() for field in REQUIRED_FIELDS):
        logger.warning("%s: skipping excerpt without id/pillar/title/guidance", identifier)
        return None
    topics = raw.get("topics")
    normalized_topics = (
        [str(topic) for topic in topics] if isinstance(topics, (list, tuple)) else []
    )
    return {
        "id": str(excerpt["id"]),
        "pillar": str(excerpt["pillar"]).strip().lower(),
        "topics": normalized_topics,
        "title": str(excerpt["title"]).strip(),
        "guidance": str(excerpt["guidance"]).strip(),
        # Provenance travels WITH the row so a citation survives being sliced
        # out of the corpus and pasted into a prompt or a ticket.
        "source": str(raw.get("source") or source),
        "weight": {
            "topic": _tokens(normalized_topics),
            "title": _tokens(excerpt["title"]),
            "guidance": _tokens(excerpt["guidance"]),
        },
    }


def _load_corpus_file(path: Path, *, source: str) -> List[Dict[str, Any]]:
    """Parse one JSON corpus file; return ``[]`` (loudly) when it is unusable."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        logger.warning("unreadable excerpt corpus %s: %s", path, exc)
        return []
    except ValueError as exc:
        logger.warning("malformed excerpt corpus %s: %s", path, exc)
        return []
    if not isinstance(payload, list):
        logger.warning("excerpt corpus %s is not a JSON array; ignored", path)
        return []
    excerpts: List[Dict[str, Any]] = []
    for position, raw in enumerate(payload):
        excerpt = _normalize(raw, source=source, identifier=f"{path.name}[{position}]")
        if excerpt is not None:
            excerpts.append(excerpt)
    return excerpts


def _extra_dirs(extra_dirs: Optional[Sequence[Any]]) -> List[Path]:
    """Explicit directories first, then ``WA_EXCERPTS_DIRS``, de-duplicated."""
    candidates: List[Any] = list(extra_dirs or [])
    env_value = os.getenv(EXTRA_DIRS_ENV, "")
    candidates.extend(part for part in env_value.split(os.pathsep) if part.strip())
    ordered: List[Path] = []
    seen: set = set()
    for candidate in candidates:
        path = Path(str(candidate)).expanduser()
        if str(path) in seen:
            continue
        seen.add(str(path))
        ordered.append(path)
    return ordered


# ---------------------------------------------------------------------------
# Corpus loading
# ---------------------------------------------------------------------------


def load_excerpts(extra_dirs: Optional[Iterable[Any]] = None) -> List[Dict[str, Any]]:
    """Bundled seed first, then every ``*.json`` corpus in the extension dirs.

    Duplicate ids resolve in favour of the BUNDLED row: the seed is curated and
    reviewed, whereas an operator file is unattended. Collisions are warned
    about rather than merged, because two different texts sharing an id means
    somebody renamed something and a citation would otherwise point at neither.
    """
    excerpts: List[Dict[str, Any]] = []
    seen_ids: set = set()

    for excerpt in _load_corpus_file(SEED_CORPUS_PATH, source=SEED_SOURCE):
        seen_ids.add(excerpt["id"])
        excerpts.append(excerpt)

    for directory in _extra_dirs(extra_dirs):
        if not directory.is_dir():
            logger.debug("excerpt directory %s does not exist; skipped", directory)
            continue
        for path in sorted(directory.glob("*.json")):
            for excerpt in _load_corpus_file(path, source=f"{EXTERNAL_SOURCE_PREFIX} {path.name}"):
                if excerpt["id"] in seen_ids:
                    logger.warning(
                        "excerpt id %r in %s collides with the bundled corpus; kept the bundled row",
                        excerpt["id"],
                        path,
                    )
                    continue
                seen_ids.add(excerpt["id"])
                excerpts.append(excerpt)

    return excerpts


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _score(excerpt: Mapping[str, Any], wanted: set) -> int:
    """Weighted token-overlap score for one excerpt against the topic tokens."""
    if not wanted:
        return 0
    weights = excerpt.get("weight") or {}
    score = 0
    for key, weight in (("topic", TOPIC_WEIGHT), ("title", TITLE_WEIGHT), ("guidance", GUIDANCE_WEIGHT)):
        score += weight * len(wanted & set(weights.get(key) or ()))
    return score


def select_excerpts(
    topics: Optional[Iterable[Any]],
    limit: int = DEFAULT_LIMIT,
    *,
    corpus: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Pick the excerpts most relevant to ``topics``, spread across pillars.

    Greedy selection: strongest overlap first, and whenever two candidates tie
    the one whose pillar is LESS represented so far wins. Pillar spread matters
    because a single dominant keyword ("encryption") otherwise pulls five
    security excerpts and teaches the agent that every problem is a security
    problem, while reliability and cost go unsaid.

    Excerpts scoring zero are dropped when better material exists - citing
    irrelevant guidance is worse than citing none, since the agent will happily
    rationalise it. With no usable topics (empty list, or nothing overlapping)
    the pillar-spread sample is returned instead, and the CALLER is expected to
    disclose that the selection was keyword-less.
    """
    try:
        wanted_limit = max(1, min(int(limit), MAX_LIMIT))
    except (TypeError, ValueError):
        wanted_limit = DEFAULT_LIMIT

    pool = list(corpus) if corpus is not None else load_excerpts()
    wanted = _tokens(list(topics or []))

    ranked: List[tuple] = []
    for position, excerpt in enumerate(pool):
        ranked.append((-_score(excerpt, wanted), position, excerpt))
    ranked.sort(key=lambda item: (item[0], item[1]))

    scored = [item for item in ranked if item[0] < 0]
    ordered = scored or ranked

    chosen: List[Dict[str, Any]] = []
    taken_ids: set = set()
    used_pillars: set = set()

    # Pass 1 honours pillar spread: a pillar is visited once while alternatives
    # remain, so "encryption" cannot buy five seats in the same argument.
    for _neg_score, _pos, excerpt in ordered:
        if len(chosen) >= wanted_limit:
            break
        pillar = str(excerpt.get("pillar") or "")
        if scored and pillar in used_pillars:
            continue
        chosen.append(_presentable(excerpt))
        taken_ids.add(excerpt["id"])
        used_pillars.add(pillar)

    # Pass 2 relaxes the spread (and admits zero-score rows) so a narrow hit-set
    # or a thin corpus still answers with ``limit`` excerpts.
    for _neg_score, _pos, excerpt in ranked:
        if len(chosen) >= wanted_limit:
            break
        if excerpt["id"] in taken_ids:
            continue
        chosen.append(_presentable(excerpt))
        taken_ids.add(excerpt["id"])

    return chosen


def _presentable(excerpt: Mapping[str, Any]) -> Dict[str, Any]:
    """Copy an excerpt WITHOUT the scorer's private token bags.

    The weights exist to rank candidates; shipping them into a prompt would burn
    tokens on bookkeeping and confuse the model with its own scaffolding.
    """
    return {key: value for key, value in excerpt.items() if key != "weight"}


def corpus_stats(corpus: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """Corpus census for diagnostics/logs: how much grounding really exists."""
    excerpts = list(corpus) if corpus is not None else load_excerpts()
    pillars = Counter(str(excerpt.get("pillar") or "?") for excerpt in excerpts)
    bundled = sum(1 for excerpt in excerpts if excerpt.get("source") == SEED_SOURCE)
    return {
        "excerpts": len(excerpts),
        "pillars": dict(pillars),
        "bundled": bundled,
        "external": len(excerpts) - bundled,
        "source_note": "curated bundle; not a live AWS fetch",
    }
