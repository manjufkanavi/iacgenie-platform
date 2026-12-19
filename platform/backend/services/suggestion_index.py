# SPDX-License-Identifier: MPL-2.0
"""Tier-1 instant prompt-suggestion index (card T5 / campaign doc §4.2).

Zero-LLM, sub-50ms suggestions served purely from ``platform/data/catalog/services.json``
(the T4 catalog artifact): lexical scoring over entry names/aliases, preference-filtered
(provider + cm_tool affinity), deterministic tie-breaks. Mirrors ``generate_prompt_suggestions``'
``(items, reason)`` convention so ``routers/prompt_suggestions`` maps 1:1 onto
``PromptSuggestionResponse`` — ``degraded == "no_catalog"`` when the artifact is missing/corrupt.

Scoring tiers (D5 — additive; tier spacing chosen so the 0.4 affinity boost never inverts tiers,
max boosted lower tier 0.5+0.4=0.9 < 1.0):

    exact name/alias match              3.0
    prefix (candidate startswith query) 2.0
    substring                           1.0
    subsequence (query >= 2 chars)      0.5
    + 0.4 cm_tool affinity boost when cm_tool in (ansible|chef|puppet) AND the entry is a
      cm-module with a non-empty ``iac[cm_tool]`` artifact list.

Deterministic sort: score desc, popularity desc, id asc; capped at ``DEFAULT_LIMIT`` items.

Scored kinds (D2, supervisor override): ``service``, ``cm-module`` AND ``pattern`` — combo-pattern
entries are Tier-1 index content (§4.2) and combo suggestions (EC2+nginx, EC2+cron) are a headline
requirement. Patterns use the SAME service-style template rule in :func:`build_item`. Higher tiers
still outrank substring-tier patterns; the top-5 cap + popularity tie-break keep noise down.

Loader cache (D1): dict keyed by ``str(path.resolve())``; entries stored ONLY on successful parse;
missing/corrupt => ``None``, NEVER cached (Q6 — a later fix works immediately, distinct bogus paths
cannot collide). No new dependencies: stdlib ``json``/``pathlib`` only; the instant path makes
zero litellm calls.
"""

import json
from pathlib import Path

DEFAULT_LIMIT = 5
_CM_TOOLS = ("ansible", "chef", "puppet")
_CATEGORIES = {"network", "compute", "storage", "database", "security", "observability", "config-mgmt", "mixed"}
_SCORED_KINDS = ("service", "cm-module", "pattern")  # D2 (overridden): patterns included


def default_catalog_path() -> Path:
    """Platform data path: ``platform/data/catalog/services.json`` (parents[2] == ``platform/``).

    Monkeypatch seam for tests (D1).
    """
    return Path(__file__).resolve().parents[2] / "data" / "catalog" / "services.json"


# Lazy singleton cache (D1): resolved-path string -> parsed entries. Failures are never cached (Q6).
_CACHE: dict[str, list[dict]] = {}


def load_catalog(path: Path | str | None = None) -> list[dict] | None:
    """Parse the catalog artifact once per resolved path; ``None`` on missing/corrupt/unreadable.

    Never raises — callers degrade gracefully (``suggest_instant`` -> ``"no_catalog"``).
    """
    p = Path(path) if path is not None else default_catalog_path()
    key = str(p.resolve())
    if key in _CACHE:
        return _CACHE[key]
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            return None
        _CACHE[key] = entries
        return entries
    except (OSError, ValueError, TypeError, AttributeError):
        return None  # missing / unreadable / corrupt — caller degrades, never raises


def reset_catalog_cache() -> None:
    """Drop every cached catalog (test hygiene)."""
    _CACHE.clear()


def _normalize(s: str) -> str:
    """Strip, lowercase, collapse whitespace (casefold-ish canonical form for lexical compare)."""
    return " ".join(s.strip().lower().split())


def _is_subsequence(query: str, candidate: str) -> bool:
    """Two-pointer char containment: every char of ``query`` appears in ``candidate`` in order."""
    it = iter(candidate)
    return all(ch in it for ch in query)


def build_item(e: dict, cm_tool: str) -> dict:
    """Map a catalog entry to the closed ``{label, template, category}`` shape (D3/D6).

    - label: entry name capped at six words.
    - template: cm-module with artifacts for the active cm_tool => imperative
      "Configure {label} with {cm_tool} using {first artifact}"; everything else (service,
      cm-module under cm_tool='none', pattern) => one_liner capitalized + sentence period,
      falling back to "Explore {label}".
    - category: entry category when it is within the response Literal enum, else "mixed".
    """
    label = " ".join((e.get("name") or "").split()[:6])
    category = e.get("category") if e.get("category") in _CATEGORIES else "mixed"
    tool_artifacts = (e.get("iac") or {}).get(cm_tool) if cm_tool in _CM_TOOLS else None
    if e.get("kind") == "cm-module" and tool_artifacts:
        template = f"Configure {label} with {cm_tool}"
        if tool_artifacts:
            template += f" using {tool_artifacts[0]}"
    else:
        ol = (e.get("one_liner") or "").strip()
        template = (ol[0].upper() + ol[1:]) if ol else f"Explore {label}"
        if template and not template.endswith("."):
            template += "."
    return {"label": label, "template": template, "category": category}


def rank_instant_suggestions(
    query: str,
    entries: list[dict],
    provider: str,
    cm_tool: str,
    limit: int = DEFAULT_LIMIT,
) -> list[dict]:
    """Pure lexical scoring + ranking — no I/O, no LLM. Returns up to ``limit`` built items.

    Filters: scored kinds only (D2 overridden); provider match OR ``provider == "shared"``
    (shared entries are always eligible). Empty/whitespace query => ``[]``.
    """
    q = _normalize(query)
    if not q:
        return []
    results: list[tuple[float, dict]] = []
    for e in entries:
        if e.get("kind") not in _SCORED_KINDS:
            continue
        if e.get("provider") not in (provider, "shared"):
            continue
        best = 0.0
        for cand in [e.get("name") or ""] + list(e.get("aliases") or []):
            c = _normalize(cand)
            if not c:
                continue
            if c == q:
                best = max(best, 3.0)    # exact name/alias match
            elif c.startswith(q):
                best = max(best, 2.0)    # prefix
            elif q in c:
                best = max(best, 1.0)    # substring
            elif len(q) >= 2 and _is_subsequence(q, c):
                best = max(best, 0.5)    # subsequence (guarded at len>=2, Q5)
        if best == 0.0:
            continue
        if (
            cm_tool in _CM_TOOLS
            and e.get("kind") == "cm-module"
            and (e.get("iac") or {}).get(cm_tool)
        ):
            best += 0.4  # cm_tool affinity boost
        results.append((best, e))
    # Deterministic sort: score desc, popularity desc, id asc.
    results.sort(key=lambda t: (-t[0], -(t[1].get("popularity") or 0.0), str(t[1].get("id") or "")))
    return [build_item(e, cm_tool) for _, e in results[:limit]]


def suggest_instant(
    query: str,
    provider: str = "aws",
    cm_tool: str = "none",
    limit: int = DEFAULT_LIMIT,
    catalog_path: Path | str | None = None,
) -> tuple[list[dict], str | None]:
    """Load the catalog and rank it. ``(items, degraded_reason)`` like the LLM lane.

    ``degraded_reason == "no_catalog"`` when ``load_catalog`` returns None (missing/corrupt);
    never raises, so the router can never 500 on a bad artifact.
    """
    entries = load_catalog(catalog_path)
    if entries is None:
        return [], "no_catalog"
    return rank_instant_suggestions(query, entries, provider, cm_tool, limit=limit), None
