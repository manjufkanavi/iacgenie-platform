# SPDX-License-Identifier: MPL-2.0
"""Intent classification for the Architect agent (EVOLUTION-PLAN F3.3).

WHAT THIS MODULE DECIDES
------------------------
One question, badly worth guessing at: given a free-text prompt ("we need a place
to run our containerised storefront"), WHICH slice of the curated recipe catalog
deserves attention? Everything downstream - shortlisting, rendering, costing -
depends on that answer being reproducible, which is why classification lives in
its own module with a HARD GUARANTEE underneath it:

    **classification never raises and never depends on the network.**

Two implementations sit behind one interface:

1. :func:`classify_intent_heuristic` - deterministic keyword scoring in pure
   Python. Same prompt in, same ``(intent, confidence)`` out, forever. This is
   the FALLBACK and also a perfectly respectable primary: the catalog ships three
   broad intent classes, and users describe deployments in a narrow vocabulary.
2. :func:`classify_intent` - the same rules reached THROUGH an injected LLM
   client, asked for strict JSON. Any failure (exception, unreachable endpoint,
   prose instead of JSON, hallucinated intent name) degrades to the heuristic and
   reports ``source="heuristic"`` so callers can tell the difference.

WHY CONFIDENCE IS COMPUTED, NOT CLAIMED
---------------------------------------
A model asked "how sure are you?" will happily emit 0.95 whatever it thinks. The
heuristic derives its number from OBSERVABLE evidence instead: how dominant the
winning intent is over its closest rival, and how much keyword mass backs it. A
prompt that mentions one incidental word lands near 0.3; a prompt spelling out
"containerised web app ... docker" lands above 0.6. Ties and empty evidence
collapse to ``("unknown", 0.0)`` - deliberately unimpressive, because an unknown
intent widens the shortlist to the WHOLE catalog (annotated ``general-fit``)
instead of quietly narrowing it onto a coin flip.

IMPORT DISCIPLINE
-----------------
Standard library only at import time. The optional LLM transport
(:class:`DefaultLlm`) imports its SDK lazily, INSIDE the call, so a worker that
never talks to a model - the common case for the heuristic path and for the entire
test-suite - pays nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Closed set of intents the agent understands. These strings are the SAME
#: ``intent_class`` values carried by the recipe manifests, so a classified
#: intent can be compared against the catalog without a translation table.
#: ``"unknown"`` is a real member, not a sentinel: it means "widen the net".
INTENT_CLASSES: tuple[str, ...] = ("web_app", "api_backend", "analytics", "unknown")

#: The subset an LLM is allowed to answer with (everything but ``unknown``,
#: which the caller infers from weak/contradictory evidence).
ANSWERABLE_INTENTS: tuple[str, ...] = ("web_app", "api_backend", "analytics")

#: Keyword evidence per intent. ENGLISH ONLY, lowercase, and matched on WORD
#: BOUNDARIES - a bare ``"app"`` would fire on "happy", and a bare ``"bi"`` would
#: fire on half the English language. Multi-word entries are kept because they
#: disambiguate ("data lake" says analytics; "lake" alone says nothing).
KEYWORD_RULES: dict[str, tuple[str, ...]] = {
    "web_app": (
        "website",
        "web site",
        "webapp",
        "web app",
        "web application",
        "landing page",
        "homepage",
        "single page app",
        "spa",
        "static site",
        "wordpress",
        "ghost",
        "cms",
        "blog",
        "portal",
        "customer portal",
        "frontend",
        "front end",
        "ui",
        "react",
        "nextjs",
        "vue",
        "angular",
        "nginx",
        "apache",
        "html",
        "browser",
        "public site",
        "hosting",
        "container",
        "containers",
        "containerized",
        "containerised",
        "docker",
        "dockerfile",
        "compose",
        "kubernetes",
        "eks",
        "load balancer",
        "load balancing",
        "alb",
        "cdn",
        "cloudfront",
        "edge",
    ),
    "api_backend": (
        "api",
        "apis",
        "rest",
        "restful",
        "graphql",
        "graph ql",
        "grpc",
        "endpoint",
        "endpoints",
        "backend",
        "back end",
        "server side",
        "serverside",
        "microservice",
        "microservices",
        "saas",
        "multi tenant",
        "multitenant",
        "tenancy",
        "crud",
        "database",
        "databases",
        "postgres",
        "postgresql",
        "mysql",
        "aurora",
        "dynamodb",
        "rds",
        "nosql",
        "orm",
        "openapi",
        "swagger",
        "oauth",
        "jwt",
        "auth service",
        "webhooks",
        "queue consumer",
    ),
    "analytics": (
        "analytics",
        "analytical",
        "analyse",
        "analyze",
        "data lake",
        "datalake",
        "lake",
        "warehouse",
        "data warehouse",
        "redshift",
        "athena",
        "glue",
        "emr",
        "spark",
        "hive",
        "presto",
        "trino",
        "snowflake",
        "bigquery",
        "etl",
        "elt",
        "pipelines",
        "ingestion",
        "parquet",
        "avro",
        "orc",
        "clickstream",
        "telemetry",
        "events feed",
        "reporting",
        "reports",
        "dashboards",
        "business intelligence",
        "bi",
        "quicksight",
        "machine learning features",
        "feature store",
        "batch jobs",
    ),
}

#: Few-shot exemplars baked into the system prompt. Six prompts, evenly spread,
#: INCLUDING one deliberate ``unknown`` so the model learns that abstaining is a
#: legal answer instead of forcing every prompt into a category.
EXAMPLE_PROMPTS: tuple[tuple[str, str], ...] = (
    (
        "We need a containerised web app served by Docker behind a load balancer.",
        "web_app",
    ),
    (
        "Deploy a WordPress website with HTTPS for our marketing landing page.",
        "web_app",
    ),
    (
        "Build a REST API backend for a multi-tenant SaaS product on PostgreSQL.",
        "api_backend",
    ),
    (
        "Host a GraphQL endpoint with JWT auth and a DynamoDB table for tenants.",
        "api_backend",
    ),
    (
        "Set up a data lake with Athena and nightly ETL into a BI warehouse.",
        "analytics",
    ),
    (
        "Spark job that ingests clickstream parquet and refreshes executive dashboards.",
        "analytics",
    ),
    (
        "Something with the blue widgets and maybe Kubernetes?",
        "unknown",
    ),
)

#: System prompt for the classification call. Strict-JSON demand plus the closed
#: intent list: a model that wanders off-script costs a wasted round trip, so the
#: instruction is blunt and the parser (:func:`parse_intent_reply`) verifies.
CLASSIFY_SYSTEM_PROMPT: str = (
    "You are the intent classifier of an infrastructure planning agent. "
    "Classify the developer's request into EXACTLY ONE of these intents:\n"
    "  - web_app: websites, web applications, containerised/Dockerised services "
    "behind a load balancer or CDN, static hosting.\n"
    "  - api_backend: APIs and their backing services - REST/GraphQL/gRPC "
    "endpoints, SaaS backends, microservices, managed databases.\n"
    "  - analytics: data lakes, warehouses, ETL/ELT pipelines, Athena/Spark/"
    "Redshift processing, BI reporting.\n"
    "  - unknown: the request does not clearly belong to any of the above.\n"
    "Reply with STRICT JSON and nothing else, shaped exactly like "
    '{"intent": "<one of web_app|api_backend|analytics|unknown>", '
    '"confidence": <number between 0 and 1>}.'
)

#: Keyword mass at which the heuristic considers the evidence saturated. Purely a
#: calibration constant: doubling it halves the confidence of mediocre prompts.
_SATURATION_POINTS: float = 4.0

_WORD_SEPARATORS = r"[\s\-_/]+"
_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")


# ---------------------------------------------------------------------------
# Matching primitives
# ---------------------------------------------------------------------------


def _phrase_pattern(keyword: str) -> re.Pattern[str]:
    """Compile ``keyword`` into a word-boundary matcher tolerant of punctuation.

    Words are separated by whitespace, hyphen, slash or underscore so that
    ``"web app"`` matches "Web App", "web-app" and "web/app" alike, while the
    surrounding ``\\b`` anchors stop "container" firing inside "containerised"
    (that phrase has its OWN entry, which is the honest way to reward it).
    """
    parts = [part for part in str(keyword).lower().split() if part]
    if not parts:
        return re.compile(r"(?!x)x")  # never matches
    body = _WORD_SEPARATORS.join(re.escape(part) for part in parts)
    return re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])")


#: Compiled view of :data:`KEYWORD_RULES`, built once at import.
_COMPILED_RULES: dict[str, tuple[tuple[str, re.Pattern[str], float], ...]] = {
    intent: tuple(
        (keyword, _phrase_pattern(keyword), float(len(keyword.split())))
        for keyword in keywords
    )
    for intent, keywords in KEYWORD_RULES.items()
}


def tokenize(text: str) -> list[str]:
    """Lowercase alphanumeric tokens - the shared currency of scoring."""
    return _TOKEN_PATTERN.findall(str(text or "").lower())


def _score_intent(normalised_prompt: str, intent: str) -> tuple[float, list[str]]:
    """Total keyword weight for ``intent`` plus the keywords that fired."""
    total = 0.0
    hits: list[str] = []
    for keyword, pattern, weight in _COMPILED_RULES.get(intent, ()):
        if pattern.search(normalised_prompt):
            total += weight
            hits.append(keyword)
    return total, hits


def score_all_intents(prompt: str) -> dict[str, float]:
    """Per-intent keyword mass for ``prompt`` (empty intents score 0.0).

    Exposed because tuning the keyword lists is a game played with numbers: a
    maintainer changing ``KEYWORD_RULES`` wants to SEE the resulting distribution
    rather than infer it from end-to-end behaviour.
    """
    haystack = str(prompt or "").lower()
    return {
        intent: _score_intent(haystack, intent)[0] for intent in KEYWORD_RULES
    }


def classify_intent_heuristic(prompt: str) -> tuple[str, float]:
    """Keyword-scored classification - deterministic, offline, never raises.

    Returns:
        ``(intent, confidence)``. ``confidence`` combines DOMINANCE (share of the
        winning intent over its closest rival) with SATURATION (absolute keyword
        mass), yielding roughly 0.3 for an incidental mention and 0.8+ for a
        prompt that spells its intent out. Ambiguity is reported honestly: tied
        leaders or zero evidence collapse to ``("unknown", 0.0)``, which tells the
        agent to widen its shortlist instead of committing to a guess.
    """
    haystack = str(prompt or "").lower()
    scores = {intent: _score_intent(haystack, intent)[0] for intent in KEYWORD_RULES}

    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    leader_intent, leader_score = ordered[0]
    runner_up_score = ordered[1][1] if len(ordered) > 1 else 0.0

    if leader_score <= 0.0:
        # No evidence at all. Guessing would fabricate certainty.
        return "unknown", 0.0

    rivals = [
        intent
        for intent, score in scores.items()
        if intent != leader_intent and abs(score - leader_score) < 1e-9
    ]
    if rivals:
        # Dead heat between equally-supported categories: abstain.
        logger.debug(
            "intent heuristic saw a tie at %.2f points (%s); answering unknown",
            leader_score,
            ", ".join(sorted([leader_intent, *rivals])),
        )
        return "unknown", 0.0

    dominance = leader_score / (leader_score + runner_up_score)
    saturation = leader_score / (leader_score + _SATURATION_POINTS)
    confidence = round(max(0.0, min(1.0, dominance * saturation)), 3)
    return leader_intent, confidence


# ---------------------------------------------------------------------------
# Parsing an LLM verdict
# ---------------------------------------------------------------------------

_JSON_OBJECT_PATTERN = re.compile(r"\{[^{}]*\}", re.DOTALL)


def parse_intent_reply(reply: Any) -> tuple[str, float]:
    """Extract ``(intent, confidence)`` from a model reply.

    Models wrap JSON in prose or markdown fences despite being told not to, so
    the first brace-delimited span is mined rather than trusting the whole
    string. Anything unusable RAISES - the caller translates that into a
    heuristic fallback, which is strictly better than acting on a fabricated
    intent.

    Raises:
        ValueError: When no JSON object is present, ``intent`` is missing, or the
            named intent is outside :data:`INTENT_CLASSES`.
    """
    text = reply if isinstance(reply, str) else str(reply or "")
    candidate: str | None = None
    for chunk in _JSON_OBJECT_PATTERN.findall(text):
        candidate = chunk
        break
    if candidate is None:
        stripped = text.strip()
        if stripped.startswith(("{", "[")):
            candidate = stripped
    if candidate is None:
        raise ValueError(f"no JSON object in model reply: {text[:120]!r}")

    try:
        payload = json.loads(candidate)
    except ValueError as exc:
        raise ValueError(f"model reply is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        # ValueError, not TypeError: every caller of this parser catches the
        raise ValueError(  # noqa: TRY004 - one exception type for one parser
            "model reply JSON is not an object"
        )

    intent = str(payload.get("intent") or "").strip().lower()
    if intent not in INTENT_CLASSES:
        raise ValueError(f"model invented an unknown intent {intent!r}")

    raw_confidence = payload.get("confidence")
    try:
        confidence = float(raw_confidence)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    if intent == "unknown":
        # An abstention carries no claim of certainty; keep the number boring.
        return "unknown", 0.0
    return intent, confidence


def build_classify_messages(prompt: str) -> list[dict[str, str]]:
    """System-plus-user message list for the classification call.

    The six :data:`EXAMPLE_PROMPTS` are folded into the system message as
    Q/A pairs - classic few-shot conditioning, which is what rescues small local
    models from drifting into chatty answers.
    """
    lines = [CLASSIFY_SYSTEM_PROMPT, "", "Examples:"]
    for index, (example_prompt, example_intent) in enumerate(EXAMPLE_PROMPTS, start=1):
        lines.append(
            f'{index}. "{example_prompt}" -> '
            f'{{"intent": "{example_intent}", "confidence": 0.9}}'
        )
    lines.append("")
    lines.append("Now classify this request:")
    return [
        {"role": "system", "content": "\n".join(lines)},
        {"role": "user", "content": str(prompt or "")},
    ]


# ---------------------------------------------------------------------------
# Client plumbing (protocol + transports)
# ---------------------------------------------------------------------------


class HeuristicLlm:
    """Network-free stand-in satisfying the LLM-client shape.

    Injecting this makes the whole flow exercisable end-to-end without a model:
    it answers the classification prompt with the very same keyword scorer the
    fallback uses. Tagged ``is_heuristic`` so :func:`classify_intent` reports
    ``source="heuristic"`` rather than claiming a model weighed in.
    """

    #: Marker consulted by :func:`classify_intent` when labelling the source.
    is_heuristic: bool = True

    def complete(self, messages: Sequence[Mapping[str, str]], **_: Any) -> str:
        """Answer the LAST user message with a heuristic JSON verdict."""
        prompt = ""
        for message in reversed(list(messages or [])):
            role = str(message.get("role") or "").lower()
            if role in ("", "user"):
                prompt = str(message.get("content") or "")
                break
        intent, confidence = classify_intent_heuristic(prompt)
        return json.dumps({"intent": intent, "confidence": confidence})

    async def acomplete(self, messages: Sequence[Mapping[str, str]], **_: Any) -> str:
        """Async twin of :meth:`complete` (nothing to await)."""
        return self.complete(messages)


class DefaultLlm:
    """Lazy bridge onto the house OpenAI-compatible endpoint.

    Construction imports NOTHING: model/base-url resolution reads environment
    variables eagerly (cheap, harmless) but the SDK arrives inside the call, so
    installations without ``litellm`` still boot and still serve heuristic
    proposals. Every transport error propagates - :func:`classify_intent` turns
    it into a fallback rather than swallowing it here, because silent degradation
    hides misconfiguration.
    """

    is_heuristic: bool = False

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 128,
        timeout: float = 30.0,
    ) -> None:
        self.model = model or os.getenv("ARCHITECT_LLM_MODEL") or _default_model()
        self.base_url = base_url or _default_base_url()
        self.api_key = api_key or os.getenv("ARCHITECT_LLM_API_KEY") or "dummy"
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self.timeout = float(timeout)

    # -- transports ------------------------------------------------------
    def _transport(self) -> Any:
        """Import the LLM SDK NOW (never at module import time)."""
        try:
            import litellm  # imported lazily on purpose
        except Exception as exc:  # pragma: no cover - depends on install
            raise RuntimeError(f"litellm transport unavailable: {exc}") from exc
        return litellm

    def _kwargs(self, messages: Sequence[Mapping[str, str]]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(message) for message in messages],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "timeout": self.timeout,
            # Classification is deterministic extraction: suppress vendor-side
            # reasoning so it cannot eat the token budget (same trick the
            # clarify agent uses).
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if self.base_url:
            # Lazy import keeps this module's stdlib-only-at-import-time promise.
            from utils.gateway_host import effective_base_url, gateway_host_override

            # loopback→gateway + Host shim (user types host-side URL)
            eff_url = effective_base_url(self.base_url)
            kwargs["api_base"] = eff_url
            mine = kwargs.get("extra_headers") or {}
            shim = gateway_host_override(eff_url, mine)
            if shim:
                kwargs["extra_headers"] = {**shim, **mine}
        if self.api_key:
            kwargs["api_key"] = self.api_key
        return kwargs

    def complete(self, messages: Sequence[Mapping[str, str]], **overrides: Any) -> str:
        """Blocking completion through the local OpenAI-compatible endpoint."""
        litellm = self._transport()
        kwargs = self._kwargs(messages)
        kwargs.update(overrides)
        response = litellm.completion(**kwargs)
        return _choice_text(response)

    async def acomplete(self, messages: Sequence[Mapping[str, str]], **overrides: Any) -> str:
        """Async completion; falls back to a thread hop when only sync exists."""
        litellm = self._transport()
        kwargs = self._kwargs(messages)
        kwargs.update(overrides)
        try:
            response = await litellm.acompletion(**kwargs)
        except AttributeError:  # pragma: no cover - SDK without async surface
            response = await asyncio.to_thread(litellm.completion, **kwargs)
        return _choice_text(response)


def _choice_text(response: Any) -> str:
    """Pull ``choices[0].message.content`` out of either SDK response shape."""
    choices = getattr(response, "choices", None)
    if not choices and isinstance(response, dict) and response.get("choices"):
        choices = response["choices"]
    if not choices:
        raise ValueError("LLM returned no choices")
    first = choices[0]
    if isinstance(first, dict):
        message = first.get("message") or {}
        text = message.get("content") if isinstance(message, dict) else None
        return str(text if text is not None else first.get("text") or "")
    message = getattr(first, "message", None)
    content = getattr(message, "content", None)
    if content is None:
        content = getattr(first, "text", "")
    return str(content or "")


def _default_base_url() -> str:
    """Base URL precedence, mirroring ``llm/model_config`` conventions."""
    for var in (
        "ARCHITECT_LLM_BASE_URL",
        "LMSTUDIO_API_BASE",
        "OLLAMA_API_BASE",
        "CUSTOM_API_BASE",
        "OPENAI_API_BASE",
    ):
        value = os.getenv(var)
        if value:
            return value
    return "http://127.0.0.1:8000/v1"


def _default_model() -> str:
    for var in ("ARCHITECT_LLM_MODEL", "CLARIFY_MODEL_NAME", "GENERATE_MODEL_NAME"):
        value = os.getenv(var)
        if value:
            return value
    return "local-model"


def resolve_llm(preferred: Any = None) -> Any:
    """Pick the client to use: explicit injection wins, else the lazy default."""
    if preferred is not None:
        return preferred
    return DefaultLlm()


# ---------------------------------------------------------------------------
# Public classification entry points
# ---------------------------------------------------------------------------


def _pick_invoker(llm: Any) -> Any:
    """Find the completion method a client actually offers.

    Duck-typing on purpose: this codebase has met clients exposing ``complete``,
    ``acomplete``, ``chat``, ``generate`` and bare callables, and none of them
    should need an adapter class just to be classified against.
    """
    for name in ("acomplete", "complete", "chat", "generate", "run"):
        candidate = getattr(llm, name, None)
        if callable(candidate):
            return candidate
    if callable(llm):
        return llm
    raise TypeError("LLM client exposes no usable completion method")


def _prompt_text(messages: Sequence[Mapping[str, str]]) -> str:
    """Concatenate user turns - the fallback argument shape some clients want."""
    parts = [
        str(message.get("content") or "")
        for message in messages or []
        if str(message.get("role") or "user").lower() != "system"
    ]
    return "\n".join(part for part in parts if part)


def _dispatch(invoke: Any, messages: list[dict[str, str]]) -> Any:
    """Call ``invoke`` trying the shapes clients in the wild accept.

    Positional messages first (the norm), then keyword, then the flattened prompt
    string. A ``TypeError`` from one shape is treated as "wrong arity", not as a
    modelling failure; if all three fail the LAST error propagates and the caller
    degrades to the heuristic.
    """
    attempts = (
        lambda: invoke(messages),
        lambda: invoke(messages=messages),
        lambda: invoke(_prompt_text(messages)),
    )
    last: BaseException | None = None
    for attempt in attempts:
        try:
            return attempt()
        except TypeError as exc:
            last = exc
    assert last is not None
    raise last



def _request_raw_reply(llm: Any, messages: list[dict[str, str]]) -> str:
    """Call whichever completion verb the client offers, draining coroutines.

    Supports the shapes seen in this codebase (``complete``/``chat``/``generate``
    or a bare callable) and tolerates sync-or-async implementations. Calling an
    ASYNC client from a thread that already has a running loop cannot be awaited
    safely, so that combination raises - callers needing async use
    :func:`aclassify_intent`.
    """
    invoke = _pick_invoker(llm)
    result = _dispatch(invoke, messages)

    if hasattr(result, "__await__"):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No loop here, so driving it ourselves is safe and unavoidable.
            return str(asyncio.run(_await_anything(result)))
        raise RuntimeError(
            "async LLM client called from a running event loop; "
            "use await aclassify_intent(llm, prompt) instead"
        )
    return str(result)


async def _await_anything(awaitable: Any) -> Any:
    if hasattr(awaitable, "__await__"):
        return await awaitable
    return awaitable


def classify_intent(llm: Any, prompt: str) -> tuple[str, float, str | None]:
    """Classify ``prompt`` through ``llm``, degrading to the heuristic on trouble.

    Args:
        llm: Any object offering a completion method (see :class:`HeuristicLlm`
            and :class:`DefaultLlm`), or ``None`` for the pure-heuristic path.
        prompt: The developer's free text.

    Returns:
        ``(intent, confidence, source)`` where ``source`` is ``"llm"`` only when a
        model really answered with a parsable, in-vocabulary intent; otherwise
        ``"heuristic"``. NEVER raises: a classification outage must degrade the
        proposal, not abort it.
    """
    fallback = classify_intent_heuristic(prompt)
    if llm is None or getattr(llm, "is_heuristic", False):
        return fallback[0], fallback[1], "heuristic"

    try:
        reply = _request_raw_reply(llm, build_classify_messages(prompt))
        intent, confidence = parse_intent_reply(reply)
    except Exception as exc:  # noqa: BLE001 - by design: never propagate
        logger.warning(
            "LLM intent classification failed (%s); falling back to keywords", exc
        )
        return fallback[0], fallback[1], "heuristic"

    logger.debug("LLM classified intent as %s (%.2f)", intent, confidence)
    return intent, confidence, "llm"


async def aclassify_intent(llm: Any, prompt: str) -> tuple[str, float, str | None]:
    """Async flavour of :func:`classify_intent` (awaits async clients correctly).

    Identical contract, identical fallbacks; the agent prefers this because
    :meth:`~services.architect.agent.ArchitectAgent.propose` already runs inside
    an event loop where a blocking completion would stall every co-request.
    """
    fallback = classify_intent_heuristic(prompt)
    if llm is None or getattr(llm, "is_heuristic", False):
        return fallback[0], fallback[1], "heuristic"

    try:
        reply = await _arequest_raw_reply(llm, build_classify_messages(prompt))
        intent, confidence = parse_intent_reply(reply)
    except Exception as exc:  # noqa: BLE001 - by design: never propagate
        logger.warning(
            "LLM intent classification failed (%s); falling back to keywords", exc
        )
        return fallback[0], fallback[1], "heuristic"

    logger.debug("LLM classified intent as %s (%.2f)", intent, confidence)
    return intent, confidence, "llm"


async def _arequest_raw_reply(llm: Any, messages: list[dict[str, str]]) -> str:
    """Awaitable companion of :func:`_request_raw_reply`."""
    invoke = _pick_invoker(llm)
    result = _dispatch(invoke, messages)
    return str(await _await_anything(result))


__all__ = [
    "ANSWERABLE_INTENTS",
    "CLASSIFY_SYSTEM_PROMPT",
    "EXAMPLE_PROMPTS",
    "INTENT_CLASSES",
    "KEYWORD_RULES",
    "DefaultLlm",
    "HeuristicLlm",
    "aclassify_intent",
    "build_classify_messages",
    "classify_intent",
    "classify_intent_heuristic",
    "parse_intent_reply",
    "resolve_llm",
    "score_all_intents",
    "tokenize",
]
