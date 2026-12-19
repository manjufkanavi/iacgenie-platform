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
from typing import Any, Optional

from llm.error_classification import classify_llm_error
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
    return f"""You are a senior multi-cloud cloud architect AND configuration-management engineer helping users describe infrastructure in one sentence. The user is typing a prompt into an infrastructure generator; suggest up to 5 complete, concrete infrastructure definitions they could ask for, inspired by what they started typing.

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

        # Cap at 5 (service contract)
        return (suggestions[:5], None)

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
