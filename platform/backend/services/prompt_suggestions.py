# SPDX-License-Identifier: MPL-2.0
"""LLM-powered prompt suggestion service for the GeneratorUI landing page.

Stateless single-shot autocomplete: takes a partial infrastructure prompt, calls
an AWS-Solutions-Architect-persona LLM, parses strict-JSON suggestions, caps at 5.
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
# System Prompt (VERBATIM from binding plan §4.2 — DO NOT MODIFY)
# ============================================================================

PROMPT_SUGGESTION_SYSTEM_PROMPT = """You are a senior AWS solutions architect helping users describe infrastructure in one sentence. The user is typing a prompt into an infrastructure generator; suggest up to 5 complete, concrete infrastructure definitions they could ask for, inspired by what they started typing.

RULES:
1. Return ONLY a valid JSON array. No markdown fences, no code blocks, no text before or after. Your first character must be "[" and your last character must be "]".
2. Each element MUST be an object with exactly these keys:
   - "label": a short human title, at most 6 words (e.g. "VPC with public/private subnets")
   - "template": the full prompt to insert — ONE imperative sentence naming concrete AWS services (e.g. "Deploy a VPC with public and private subnets across two AZs with a NAT gateway")
   - "category": exactly one of "network", "compute", "storage", "database", "security", "observability", "config-mgmt", "mixed"
3. Be diverse: cover different categories when the user's partial text allows, and prefer the interpretation closest to what they typed.
4. Name only real, currently-available AWS services (EC2, EKS, Fargate, Lambda, S3, RDS, DynamoDB, ElastiCache, Aurora, VPC, ALB, CloudFront, WAF, KMS, IAM, CloudWatch, EFS, Route53, ACM...). Never invent service names.
5. Never return an empty array unless the input is genuinely nonsensical — always give your best 5 guesses.
6. Do not echo the user's partial text verbatim; complete or redirect it.

EXAMPLES
Input: "eks"
[{"label":"EKS cluster with Redis","template":"Deploy an EKS cluster with ElastiCache Redis and install OpenLiteSpeed via Helm in us-west-2","category":"compute"},{"label":"EKS with ALB ingress","template":"Stand up an EKS cluster behind an Application Load Balancer using AWS Load Balancer Controller","category":"network"},{"label":"EKS node group autoscaling","template":"Configure an EKS managed node group with autoscaling and a launch template","category":"compute"},{"label":"EKS observability stack","template":"Add CloudWatch Container Insights dashboards and alarms to an EKS cluster","category":"observability"},{"label":"EKS + Fargate profiles","template":"Create an EKS cluster with a Fargate profile for namespace isolation","category":"compute"}]

Input: "s3 site"
[{"label":"S3 static site with CloudFront","template":"Deploy an S3 static website behind CloudFront with Origin Access Control","category":"storage"},{"label":"Versioned S3 bucket","template":"Create a versioned S3 bucket with lifecycle rules transitioning objects to Glacier","category":"storage"},{"label":"S3 + Lambda trigger","template":"Create an S3 bucket that invokes a Lambda function on object creation","category":"compute"},{"label":"Encrypted S3 bucket","template":"Create an S3 bucket encrypted with a KMS customer-managed key and deny unencrypted uploads","category":"security"},{"label":"Static site with Route53","template":"Host a static website on S3 with a Route53 alias record and an ACM certificate","category":"network"}]"""

# ============================================================================
# Category Enum
# ============================================================================

SUGGESTION_CATEGORIES = ("network", "compute", "storage", "database", "security", "observability", "config-mgmt", "mixed")

# ============================================================================
# Main Service Function
# ============================================================================


async def generate_prompt_suggestions(
    prompt: str, model_config: dict[str, Any]
) -> tuple[list[dict[str, str]], Optional[str]]:
    """Generate LLM-backed prompt suggestions.

    Args:
        prompt: User's partial infrastructure request (already stripped server-side)
        model_config: Normalized DB model-config dict with provider/model_name/api_key/base_url/etc.

    Returns:
        (suggestions, degraded_reason) tuple:
          - suggestions: list of {"label": str, "template": str, "category": str} dicts, 0–5 items
          - degraded_reason: None if success, else one of:
            * "no_model_config" — caller should not invoke this function (router checks first)
            * "model_error" — model unreachable/auth rejected/5xx
            * "timeout" — generation exceeded 20s
            * "malformed_json" — model returned non-parseable output

    NEVER RAISES — all exceptions caught and mapped to degraded reasons.
    """
    try:
        # Lazy import so tests can monkeypatch litellm.acompletion
        import litellm

        provider = model_config.get("provider", "openai")
        model = model_config["model_name"]
        api_key = model_config.get("api_key")
        base_url = model_config.get("base_url")

        # Provider → litellm prefix mapping (conventions from clarify_agent.py:535–544)
        if provider == "openai":
            litellm_model = model
        elif provider in ["custom", "lmstudio"]:
            litellm_model = f"openai/{model}"
        elif provider == "ollama":
            litellm_model = f"ollama/{model}"
        elif provider == "claude":
            litellm_model = f"anthropic/{model}"
        else:
            litellm_model = f"{provider}/{model}"

        kwargs: dict[str, Any] = {
            "model": litellm_model,
            "messages": [
                {"role": "system", "content": PROMPT_SUGGESTION_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 300,
            "timeout": 20.0,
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
