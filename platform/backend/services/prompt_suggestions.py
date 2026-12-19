# SPDX-License-Identifier: MPL-2.0
"""LLM-powered prompt suggestion service for the GeneratorUI landing page.

Stateless single-shot autocomplete: takes a partial infrastructure prompt, calls
a multi-cloud cloud-architect + configuration-management-engineer persona LLM, parses strict-JSON suggestions, caps at 5.
Never raises — returns (suggestions, degraded_reason) tuple for graceful degradation.

Conventions copied from agents/clarify_agent.py::_llm_chat (provider-prefix map,
effective_base_url + gateway_host_override, num_retries=0, enable_thinking:False,
response_format json_object for openai-family providers).
"""

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional

from llm.error_classification import classify_llm_error
from services.suggestion_index import default_catalog_path, load_catalog, reset_catalog_cache  # noqa: F401  (reset_catalog_cache kept per plan T6 reuse contract)
from utils.gateway_host import effective_base_url, gateway_host_override

logger = logging.getLogger(__name__)

# ============================================================================
# Persona blocks — byte-stable per (provider, cm_tool) combo for KV-cache reuse.
# Layout per campaign doc §4.3: stable SYSTEM prefix; dynamic prefs + partial
# prompt live in the USER message tail. P2.1 adds a catalog digest + prefix-
# bucket cache on top of this layout — NOT part of this card.
# ============================================================================

_PROVIDER_RULES: dict[str, str] = {
    "aws": (
        "Name only real, currently-available AWS services (EC2, EKS, Fargate, Lambda, "
        "S3, RDS, DynamoDB, ElastiCache, Aurora, VPC, ALB, CloudFront, WAF, KMS, IAM, "
        "CloudWatch, EFS, Route53, ACM...). Never invent service names."
    ),
    "gcp": (
        "Name only real, currently-available Google Cloud products (Compute Engine, GKE, "
        "Cloud Run, Cloud Functions, Cloud Storage, Cloud SQL, Firestore, Bigtable, "
        "Memorystore, VPC, Cloud Load Balancing, Cloud CDN, Cloud Armor, Cloud KMS, IAM, "
        "Cloud Monitoring, Filestore, Cloud DNS, Certificate Manager...). Never invent product names."
    ),
    "azure": (
        "Name only real, currently-available Microsoft Azure services (Virtual Machines, "
        "AKS, Container Instances, App Service, Functions, Blob Storage, Azure SQL, "
        "Cosmos DB, Redis Cache, Azure Database for PostgreSQL, VNet, Load Balancer, "
        "Front Door, Web Application Firewall, Key Vault, Entra ID, Monitor, Azure Files, "
        "DNS Zones...). Never invent service names."
    ),
}

_CM_RULES: dict[str, str] = {
    "none": (
        "This project has NO configuration-management tool elected. Express the "
        "configuration half as plain OS-level setup — cron jobs, systemd timers, nginx "
        "installed via cloud-init/userdata, logrotate, certbot TLS — and do NOT use "
        "ansible/chef/puppet jargon."
    ),
    "ansible": (
        "Express the configuration half in Ansible vocabulary: roles, playbooks, tasks, "
        "handlers (e.g. '...provisioned and configured by an Ansible role that installs "
        "nginx and a cron job for log rotation')."
    ),
    "chef": (
        "Express the configuration half in Chef vocabulary: cookbooks, recipes, resources "
        "(e.g. '...bootstrapped with a Chef cookbook and recipe that installs nginx and "
        "manages TLS certificates')."
    ),
    "puppet": (
        "Express the configuration half in Puppet vocabulary: modules, classes, profiles "
        "(e.g. '...managed by a Puppet module/class that installs nginx and configures "
        "systemd timers')."
    ),
}

_PROVIDER_EXAMPLES: dict[str, str] = {
    "aws": (
        'Input: "eks"\n'
        '[{"label":"EKS cluster with Redis","template":"Deploy an EKS cluster with ElastiCache Redis and install OpenLiteSpeed via Helm in us-west-2","category":"compute"},'
        '{"label":"EKS with ALB ingress","template":"Stand up an EKS cluster behind an Application Load Balancer using AWS Load Balancer Controller","category":"network"},'
        '{"label":"EKS observability stack","template":"Add CloudWatch Container Insights dashboards and alarms to an EKS cluster","category":"observability"}]'
    ),
    "gcp": (
        'Input: "gce"\n'
        '[{"label":"GCE + nginx web tier","template":"Provision a Compute Engine instance running nginx as a web server behind a Cloud HTTP(S) Load Balancer","category":"compute"},'
        '{"label":"GKE with Cloud SQL","template":"Create a GKE cluster whose pods reach Cloud SQL for PostgreSQL through the Cloud SQL Auth Proxy","category":"database"},'
        '{"label":"Cloud Run service","template":"Deploy a containerized app to Cloud Run with autoscaling and Cloud Monitoring uptime checks","category":"compute"}]'
    ),
    "azure": (
        'Input: "vm"\n'
        '[{"label":"VM + nginx web tier","template":"Provision an Azure Virtual Machine running nginx behind an Azure Load Balancer with Network Security Group rules","category":"compute"},'
        '{"label":"AKS with Monitor","template":"Create an AKS cluster with Azure Monitor Container Insights dashboards and log-analytics alerts","category":"observability"},'
        '{"label":"App Service + TLS","template":"Host a web app in Azure App Service with a managed TLS certificate and a custom domain","category":"network"}]'
    ),
}


def _build_system_prompt(provider: str, cm_tool: str) -> str:
    """Compose the SYSTEM message. Byte-stable for a given (provider, cm_tool).

    Unknown values fall back to the defaults (aws/none) so a bad preference can
    never produce an unstable or empty prompt.
    """
    provider = provider if provider in _PROVIDER_RULES else "aws"
    cm_tool = cm_tool if cm_tool in _CM_RULES else "none"
    base = f"""You are a senior multi-cloud cloud architect AND configuration-management engineer helping users describe infrastructure in one sentence. The user is typing a prompt into an infrastructure generator; suggest up to 5 complete, concrete infrastructure definitions they could ask for, inspired by what they started typing.

RULES:
1. Return ONLY a valid JSON array. No markdown fences, no code blocks, no text before or after. Your first character must be "[" and your last character must be "]".
2. Each element MUST be an object with exactly these keys:
   - "label": a short human title, at most 6 words (e.g. "VPC with public/private subnets")
   - "template": the full prompt to insert — ONE imperative sentence naming concrete resources and what runs or gets configured inside them (e.g. "Deploy an EC2 instance with nginx installed via an Ansible role and a security group allowing 80/443")
   - "category": exactly one of "network", "compute", "storage", "database", "security", "observability", "config-mgmt", "mixed"
3. Suggest STACKS, not single services: pair every cloud resource with what runs or gets configured inside it — an nginx web server, cron jobs, systemd timers, TLS certificates, log rotation, monitoring agents.
4. {_PROVIDER_RULES[provider]}
5. {_CM_RULES[cm_tool]}
6. Be diverse: cover different categories when the user's partial text allows, and prefer the interpretation closest to what they typed.
7. Never return an empty array unless the input is genuinely nonsensical — always give your best 5 guesses.
8. Do not echo the user's partial text verbatim; complete or redirect it.

EXAMPLES
{_PROVIDER_EXAMPLES[provider]}"""

    digest = _get_catalog_digest(provider, cm_tool)   # AFTER provider/cm_tool normalization
    if digest:
        base += "\n\n" + digest
    return base


def _build_user_message(prompt: str, provider: str, cm_tool: str, output_type: str) -> str:
    """USER message = the user's partial prompt, then the resolved-preferences tail.

    Deterministic given (prompt, provider, cm_tool, output_type) — everything
    dynamic lives HERE so the SYSTEM prefix stays cache-stable (§4.3).
    """
    return (
        f"{prompt}\n\n"
        f"[Resolved preferences]\n"
        f"- Cloud provider: {provider}\n"
        f"- Configuration management: {cm_tool}\n"
        f"- Output type: {output_type}\n"
        f"Tailor every suggestion to these preferences."
    )


# ============================================================================
# Category Enum
# ============================================================================

SUGGESTION_CATEGORIES = ("network", "compute", "storage", "database", "security", "observability", "config-mgmt", "mixed")

# ============================================================================
# T6 — Catalog-backed anti-hallucination post-filter (silent, fail-open)
# ============================================================================
# Drops suggestions that name a DISTINCTIVE service of ANOTHER provider before
# they reach the user (e.g. an AWS "EC2 + ALB" stack under provider="gcp").
# Guarantees (see campaign card T6, Q1-Q5):
#   * drop set = any distinctive service name/alias of another provider in the
#     catalog (no popularity gating); only ``kind == "service"`` entries indexed.
#   * ambiguous tokens (mapped to >1 provider, e.g. iam/vpc/load balancer) are
#     NEVER dropped; generic single-provider terms suppressed via stopword set.
#   * conservative KEEP for names absent from the catalog — the guarantee is
#     "no OTHER PROVIDER'S REAL service", not "no fabrication whatsoever".
#   * empty-after-filter returns ([], None) silently (frontend falls back to
#     local/index tiers); the degraded enum is unchanged.
#   * filter runs BEFORE the [:5] cap so dropped hallucinations don't consume slots.
# Never raises on catalog problems: fail-open + logger.warning. Stdlib only.

_CLOUD_PROVIDERS = ("aws", "gcp", "azure")

# Curated initial generic-term set (Q3): measured single-provider generic terms
# that must never trigger a drop. Centralized tunable constant. Bare generic
# words absent from the catalog are harmless no-ops.
_GENERIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "vm", "vmss", "virtual machine", "virtual machines", "kubernetes",
        "object storage", "file storage", "network", "queue", "dns", "cdn",
        "bi", "pd", "logs", "glue", "vpn", "machine learning", "container",
        "containers", "web server", "database", "storage", "compute", "cache",
        "serverless", "docker", "monitoring", "logging", "firewall",
        "load balancing", "content delivery", "domain name", "encryption",
        "identity", "analytics", "search", "mail", "email", "gpu", "cpu",
        "sql", "api", "node", "host", "key", "app", "image", "volume",
        "bucket", "table", "topic", "stream", "cluster", "instance",
        "subnet", "gateway", "endpoint", "proxy", "replica", "backup",
        "registry", "function",
    }
)


def _normalize(s: str) -> str:
    """Lowercase + collapse whitespace (same canonical form as suggestion_index)."""
    return " ".join(s.strip().lower().split())


class _GuardrailIndex:
    """Per-catalog drop vocabulary: one compiled cross-provider regex per provider.

    Built ONCE per catalog load and cached (latency constraint): per-request cost
    is a single ``regex.search()`` per suggestion item (<=5), not a nested scan.
    """

    def __init__(self, drop_regex: dict[str, re.Pattern]):
        self._drop_regex = drop_regex

    @classmethod
    def build(cls, entries: list[dict]) -> "_GuardrailIndex":
        """Walk catalog entries (``kind == 'service'`` only) and precompile drop regexes.

        Token -> providers map; tokens attributed to >1 provider (ambiguous) or
        listed in ``_GENERIC_STOPWORDS`` are excluded from the drop vocabulary;
        non-service kinds (pattern/cm-module) and non-cloud providers (shared)
        are never indexed.
        """
        token_providers: dict[str, set[str]] = {}
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("kind") != "service":
                continue
            provider = entry.get("provider")
            if provider not in _CLOUD_PROVIDERS:
                continue  # shared / unknown providers never contribute drop tokens
            tokens = {entry.get("name") or ""}
            aliases = entry.get("aliases")
            if isinstance(aliases, list):
                tokens.update(a for a in aliases if isinstance(a, str))
            for raw_token in tokens:
                token = _normalize(raw_token)
                if not token or token in _GENERIC_STOPWORDS:
                    continue
                token_providers.setdefault(token, set()).add(provider)

        drop_regex: dict[str, re.Pattern] = {}
        for selected in _CLOUD_PROVIDERS:
            distinctive = sorted(
                token
                for token, providers in token_providers.items()
                if len(providers) == 1 and selected not in providers  # ambiguous (>1) excluded
            )
            if distinctive:
                pattern = "|".join(
                    rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])" for token in distinctive
                )
                drop_regex[selected] = re.compile(pattern)
        return cls(drop_regex)

    def filter(self, suggestions: list[dict], provider: str) -> list[dict]:
        """Silently DROP items referencing >=1 distinctive service of another provider."""
        if provider not in _CLOUD_PROVIDERS:
            return suggestions  # unknown/None provider -> lenient, no filtering
        rx = self._drop_regex.get(provider)
        if rx is None:
            return suggestions
        kept = []
        for item in suggestions:
            text = _normalize(f"{item.get('label', '')} {item.get('template', '')}")
            if rx.search(text):
                continue  # cross-provider hallucination -> DROP silently
            kept.append(item)
        return kept


# Lazy per-resolved-path cache (built once per catalog load); failures never cached.
_GUARDRAIL_CACHE: dict[str, _GuardrailIndex] = {}


def _get_guardrail_index(path=None) -> Optional[_GuardrailIndex]:
    """Cached index for the catalog at ``path`` (default artifact path); ``None`` = fail-open.

    NEVER raises: catalog missing/corrupt/loader exceptions all degrade to ``None``
    with a ``logger.warning`` (filter skipped -> parsed items pass through unchanged).
    """
    try:
        resolved = Path(path).resolve() if path is not None else default_catalog_path().resolve()
        key = str(resolved)
        cached = _GUARDRAIL_CACHE.get(key)
        if cached is not None:
            return cached
        entries = load_catalog(path)
        if entries is None:
            logger.warning("T6 guardrail: catalog unavailable (%s) — filtering skipped (fail-open)", key)
            return None
        index = _GuardrailIndex.build(entries)
        _GUARDRAIL_CACHE[key] = index
        return index
    except Exception as e:  # noqa: BLE001 - fail-open on ANY catalog problem
        logger.warning(f"T6 guardrail: index build failed ({e}) — filtering skipped (fail-open)")
        return None


def reset_guardrail_index_cache() -> None:
    """Drop every cached guardrail index (test hygiene)."""
    _GUARDRAIL_CACHE.clear()


def _guardrail_filter(
    suggestions: list[dict], provider: str, index: Optional[_GuardrailIndex] = None
) -> list[dict]:
    """Pure wrapper: apply the catalog guardrail; ``index=None`` -> look up cache.

    NEVER raises — any filter failure returns ``suggestions`` unchanged (fail-open).
    """
    if index is None:
        index = _get_guardrail_index()
    if index is None:
        return suggestions
    try:
        return index.filter(suggestions, provider)
    except Exception as e:  # noqa: BLE001 - fail-open, never propagates
        logger.warning(f"T6 guardrail: filter failed ({e}) — items returned unchanged (fail-open)")
        return suggestions


# ============================================================================
# T7 Change 1 — deterministic catalog digest in the byte-stable SYSTEM prefix
# ============================================================================
# Top services + combo patterns for the (provider, cm_tool) combo, embedded in
# the SYSTEM message so vLLM-style automatic-prefix-caching sees a stable, rich
# shared prefix. Byte-identical to pre-T7 whenever the digest is empty (e.g.
# catalog unavailable). Selection rule (supervisor): popularity desc, id asc —
# the id tiebreak is load-bearing for byte-stability (real popularity ties).

_DIGEST_SERVICE_LIMIT = 40
_DIGEST_PATTERN_LIMIT = 10


def _render_digest(provider: str, entries: list[dict]) -> str:
    def _rank(kind: str) -> list[dict]:
        sel = [e for e in entries
               if isinstance(e, dict) and e.get("kind") == kind
               and e.get("provider") == provider]
        sel.sort(key=lambda e: (-(e.get("popularity") or 0.0), str(e.get("id") or "")))
        return sel
    svcs = _rank("service")[:_DIGEST_SERVICE_LIMIT]
    pats = _rank("pattern")[:_DIGEST_PATTERN_LIMIT]
    if not svcs and not pats:
        return ""
    clean = lambda e: " ".join(str(e.get("name") or "").split())
    lines = [f"CATALOG DIGEST (verified {provider.upper()} services and stack combos — prefer naming these):"]
    if svcs:
        lines.append("Services: " + ", ".join(clean(e) for e in svcs))
    if pats:
        lines.append("Combos: " + "; ".join(clean(e) for e in pats))
    return "\n".join(lines)


_DIGEST_CACHE: dict[tuple[str, str], str] = {}   # (provider, cm_tool) -> digest


def _get_catalog_digest(provider: str, cm_tool: str) -> str:
    key = (provider, cm_tool)
    cached = _DIGEST_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        entries = load_catalog()          # module-global name → test-patchable
    except Exception as e:                # noqa: BLE001
        logger.warning(f"T7 digest: catalog load raised ({e}) — digest omitted (fail-open)")
        return ""                          # NOT cached — retry next request
    if entries is None:
        return ""                          # catalog unavailable — NOT cached
    digest = _render_digest(provider, entries)   # may be "" (no matching entries)
    _DIGEST_CACHE[key] = digest               # cache even "" when catalog loaded fine
    return digest


def reset_digest_cache() -> None:
    _DIGEST_CACHE.clear()


# ============================================================================
# T7 Change 2 — prefix-bucket response cache (in-process, bounded LRU + TTL)
# ============================================================================
# Repeated typing bursts that share a prompt prefix + combo hit warm results
# without calling the model. Key = (bucket, provider, cm_tool) per card spec
# (output_type/model_config deliberately excluded — Q1/Q7). OrderedDict gives
# O(1) true LRU; Lock makes ops safe off-event-loop; monotonic clock is immune
# to wall-clock/NTP jumps (_CACHE_CLOCK is the monkeypatchable test seam).
# TTL expiry is lazy (checked on get). Failures and fail-open (guardrail index
# None) results are NEVER cached (Q2/Q5).

_PREFIX_CACHE_TTL_SECONDS = 600.0    # ~10 min
_PREFIX_CACHE_MAX_ENTRIES = 200      # LRU bound

_CACHE_CLOCK: Callable[[], float] = time.monotonic   # test seam


def _prompt_bucket(prompt: str) -> str:
    """First ≤4 alphanumeric chars of the lowercased prompt; '' when none."""
    return "".join(ch for ch in prompt.lower() if ch.isalnum())[:4]


class _PrefixBucketCache:
    def __init__(self, ttl_seconds: float = _PREFIX_CACHE_TTL_SECONDS,
                 max_entries: int = _PREFIX_CACHE_MAX_ENTRIES):
        self._ttl = ttl_seconds
        self._max = max_entries
        self._data: "OrderedDict[tuple[str, str, str], tuple[float, list[dict]]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, str, str]) -> Optional[list[dict]]:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            ts, value = entry
            if _CACHE_CLOCK() - ts >= self._ttl:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def put(self, key: tuple[str, str, str], value: list[dict]) -> None:
        now = _CACHE_CLOCK()
        with self._lock:
            self._data[key] = (now, list(value))
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


_PREFIX_CACHE = _PrefixBucketCache()


def reset_prefix_cache() -> None:
    _PREFIX_CACHE.clear()


# ============================================================================
# Main Service Function
# ============================================================================


async def generate_prompt_suggestions(
    prompt: str,
    model_config: dict[str, Any],
    provider: str = "aws",
    cm_tool: str = "none",
    output_type: str = "opentofu",
) -> tuple[list[dict[str, str]], Optional[str]]:
    """Generate LLM-backed prompt suggestions.

    Args:
        prompt: User's partial infrastructure request (already stripped server-side)
        model_config: Normalized DB model-config dict with provider/model_name/api_key/base_url/etc.
        provider: Resolved cloud provider ('aws'|'gcp'|'azure') from the router's preference resolution.
        cm_tool: Resolved configuration-management tool ('none'|'ansible'|'chef'|'puppet').
        output_type: Resolved output-type hint ('opentofu'|'docker'|'kubernetes').

    Returns:
        (suggestions, degraded_reason) tuple:
          - suggestions: list of {"label": str, "template": str, "category": str} dicts, 0–5 items
          - degraded_reason: None if success, else one of:
            * "no_model_config" — caller should not invoke this function (router checks first)
            * "model_error" — model unreachable/auth rejected/5xx
            * "timeout" — generation exceeded 4s
            * "malformed_json" — model returned non-parseable output

    NEVER RAISES — all exceptions caught and mapped to degraded reasons.
    """
    try:
        # T7: prefix-bucket response cache — warm hit skips the LLM entirely.
        # '' bucket (zero alnum chars, e.g. "!!!") bypasses the cache entirely.
        cache_key: Optional[tuple[str, str, str]] = None
        bucket = _prompt_bucket(prompt)
        if bucket:
            cache_key = (bucket, provider, cm_tool)
            cached = _PREFIX_CACHE.get(cache_key)
            if cached is not None:
                return (list(cached), None)   # hit: no litellm call, degraded null

        # Lazy import so tests can monkeypatch litellm.acompletion
        import litellm

        llm_provider = model_config.get("provider", "openai")
        model = model_config["model_name"]
        api_key = model_config.get("api_key")
        base_url = model_config.get("base_url")

        # Provider → litellm prefix mapping (conventions from clarify_agent.py:535–544)
        if llm_provider == "openai":
            litellm_model = model
        elif llm_provider in ["custom", "lmstudio"]:
            litellm_model = f"openai/{model}"
        elif llm_provider == "ollama":
            litellm_model = f"ollama/{model}"
        elif llm_provider == "claude":
            litellm_model = f"anthropic/{model}"
        else:
            litellm_model = f"{llm_provider}/{model}"

        kwargs: dict[str, Any] = {
            "model": litellm_model,
            "messages": [
                {"role": "system", "content": _build_system_prompt(provider, cm_tool)},
                {"role": "user", "content": _build_user_message(prompt, provider, cm_tool, output_type)},
            ],
            "temperature": 0.2,
            "max_tokens": 200,
            "timeout": 4.0,
            "num_retries": 0,
            "chat_template_kwargs": {"enable_thinking": False},
        }

        if api_key:
            kwargs["api_key"] = api_key
        if base_url:
            # loopback→gateway + Host shim (user types host-side URL)
            eff_url = effective_base_url(base_url)
            kwargs["api_base"] = eff_url
            mine = kwargs.get("extra_headers") or {}
            shim = gateway_host_override(eff_url, mine)
            if shim:
                kwargs["extra_headers"] = {**shim, **mine}

        # NOTE: no response_format here — json_object mode forces an OBJECT
        # shape that conflicts with the persona's JSON-ARRAY contract and made
        # local models return {"query":...} wrappers that then parse to zero
        # valid items (observed malformed_json on Splash Qwen4-35B). The
        # extractor below tolerates surrounding prose AND object wrappers.
        response = await litellm.acompletion(**kwargs)

        if not response.choices:
            raise ValueError("LLM returned empty choices array")

        raw_text = response.choices[0].message.content

        # Parse: strip <think> blocks, extract JSON array, validate items
        suggestions = _parse_llm_response(raw_text)

        if len(suggestions) == 0:
            return ([], "malformed_json")

        # T6 guardrail — capture the index so we can gate caching on it (T7)
        guardrail_index = _get_guardrail_index()
        if guardrail_index is not None:
            suggestions = _guardrail_filter(suggestions, provider, index=guardrail_index)
        final = suggestions[:5]

        # T7: cache ONLY fully-valid post-filter results. When the guardrail index
        # is None (catalog missing/corrupt → fail-open), items bypassed T6
        # verification → never cached (Q2).
        if cache_key is not None and guardrail_index is not None:
            _PREFIX_CACHE.put(cache_key, final)

        return (final, None)

    except Exception as e:  # noqa: BLE001 - never raises, maps to degraded reason
        # Classify for logging only (no retry loop here)
        classification = classify_llm_error(e)
        logger.warning(f"Prompt suggestion LLM call failed ({classification}): {e}")

        # Timeout detection via message/type
        exc_str = str(e).lower()
        exc_type = type(e).__name__.lower()
        if "timeout" in exc_str or "timeout" in exc_type:
            return ([], "timeout")

        return ([], "model_error")


# ============================================================================
# Response Parsing & Validation
# ============================================================================


def _parse_llm_response(raw_text: str) -> list[dict[str, str]]:
    """Parse LLM response: strip <think>, extract JSON array, validate items.

    Conventions copied from clarify_agent.py::_parse_llm_response (:587–615):
      1. Strip <think>...</think> blocks (DeepSeek/Qwen reasoning phase)
      2. Extract first [ ... last ] (tolerates surrounding prose)
      3. Per-item validation: label/template non-empty strings, category in enum
      4. Drop invalid items silently, return only valid subset

    Returns:
        List of valid {"label": str, "template": str, "category": str} dicts.
    """
    text = raw_text.strip()

    # Strip <think> blocks (regex from clarify_agent.py:592–594)
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    # Extract JSON array: first [ ... last ] (technique from clarify_agent.py:601–608)
    start_list = text.find("[")
    end_list = text.rfind("]")

    if start_list == -1 or end_list == -1 or end_list <= start_list:
        # No array found — malformed
        return []

    json_text = text[start_list : end_list + 1]

    try:
        parsed = json.loads(json_text)
    except json.JSONDecodeError:
        return []

    # Tolerate object wrappers the model may emit despite the array contract
    # (e.g. {"suggestions": [...]}): descend into the first list-of-dicts value.
    if isinstance(parsed, dict):
        candidate = None
        for value in parsed.values():
            if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
                candidate = value
                break
        if candidate is None:
            return []
        parsed = candidate

    if not isinstance(parsed, list):
        return []

    # Validate each item
    valid_items: list[dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue

        label = item.get("label")
        template = item.get("template")
        category = item.get("category")

        # All three fields required, non-empty strings, category in enum
        if (
            isinstance(label, str)
            and label.strip()
            and isinstance(template, str)
            and template.strip()
            and isinstance(category, str)
            and category in SUGGESTION_CATEGORIES
        ):
            valid_items.append({"label": label.strip(), "template": template.strip(), "category": category})
        # Invalid items dropped silently (partial validity allowed per §4.7 degradation matrix)

    return valid_items
