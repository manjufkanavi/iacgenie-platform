# SPDX-License-Identifier: MPL-2.0
"""QA VFY-1.7 FINDING B - one shared DB model-config normaliser.

Covers ``llm.model_config.normalize_db_model_config``, the helper now shared by
``routers/workflow.py`` (/start) and ``celery_worker.py``.  The regression that
motivated it: ``base_url`` nested under ``metadata.config`` was invisible to the
Celery worker, which silently degraded to ``http://127.0.0.1:1234/v1``.
"""

import pytest

from llm.model_config import (
    DEFAULT_API_KEY,
    DEFAULT_MAX_TOKENS,
    DEFAULT_TIMEOUT,
    extract_base_url,
    normalize_db_model_config,
)


EXPECTED_KEYS = {
    "provider",
    "model_name",
    "api_key",
    "base_url",
    "max_tokens",
    "temperature",
    "timeout",
    "retry_attempts",
    "retry_delay",
}


@pytest.fixture
def qa_finding_b_payload():
    """Verbatim shape of db/adapters/postgres_adapter.get_model_config()."""
    return {
        "id": "mc-42",
        "user_id": "u-1",
        "project_id": "p-1",
        "provider": "lmstudio",
        "model": "Qwen3-Coder-30B",
        "model_name": "Qwen3-Coder-30B",
        "name": "Dev Qwen",
        "config": {"base_url": "http://10.0.0.5:18000/v1", "max_tokens": 8192},
        "api_key": None,
        "max_tokens": 8192,
        "temperature": 0.7,
        "timeout": 120,
        "retry_attempts": 3,
        "retry_delay": 1.0,
        "headers": None,
        "metadata": {},
    }


@pytest.fixture(autouse=True)
def scrub_provider_env(monkeypatch):
    """Never inherit a stray *_API_BASE from the developer shell / .env."""
    for var in ("LMSTUDIO_API_BASE", "OLLAMA_API_BASE", "CUSTOM_API_BASE", "OPENAI_API_BASE"):
        monkeypatch.delenv(var, raising=False)


# --------------------------------------------------------------------------
# base_url resolution
# --------------------------------------------------------------------------


def test_flat_base_url_is_preserved():
    cfg = {"provider": "openai", "base_url": "https://api.example.com/v1"}

    assert normalize_db_model_config(cfg)["base_url"] == "https://api.example.com/v1"


def test_nested_config_base_url_is_lifted():
    """The shape routers/workflow.py has always handled."""
    cfg = {"provider": "lmstudio", "config": {"base_url": "http://10.0.0.5:18000/v1"}}

    assert normalize_db_model_config(cfg)["base_url"] == "http://10.0.0.5:18000/v1"


def test_metadata_config_base_url_is_lifted():
    """The deeper shape postgres_adapter.get_model_config() can emit."""
    cfg = {
        "provider": "lmstudio",
        "metadata": {"config": {"base_url": "http://deep.host:9999/v1"}},
    }

    assert normalize_db_model_config(cfg)["base_url"] == "http://deep.host:9999/v1"


def test_top_level_wins_over_nested():
    cfg = {
        "provider": "lmstudio",
        "base_url": "http://top:1/v1",
        "config": {"base_url": "http://nested:2/v1"},
        "metadata": {"config": {"base_url": "http://deepest:3/v1"}},
    }

    assert normalize_db_model_config(cfg)["base_url"] == "http://top:1/v1"


def test_extract_base_url_helper_reports_absence():
    assert extract_base_url({"provider": "x"}) is None
    assert extract_base_url({"config": "not-a-dict"}) is None
    assert extract_base_url({"metadata": {"config": None}}) is None


# --------------------------------------------------------------------------
# fallbacks
# --------------------------------------------------------------------------


def test_missing_base_url_returns_none_fail_loud_contract():
    """WS1: No silent fallback — missing base_url returns None, callers must fail loudly."""
    assert normalize_db_model_config({"provider": "lmstudio"})["base_url"] is None


def test_missing_base_url_returns_none_for_ollama():
    """WS1: No silent fallback for ollama either."""
    cfg = normalize_db_model_config({"provider": "ollama"})

    assert cfg["base_url"] is None


def test_env_override_provides_base_url(monkeypatch):
    """WS1: Env var is the only sanctioned default source."""
    monkeypatch.setenv("LMSTUDIO_API_BASE", "http://env-provided:4242/v1")

    assert normalize_db_model_config({"provider": "lmstudio"})["base_url"] == (
        "http://env-provided:4242/v1"
    )


def test_env_override_does_not_shadow_a_real_base_url(monkeypatch):
    monkeypatch.setenv("LMSTUDIO_API_BASE", "http://env-provided:4242/v1")
    cfg = {"provider": "lmstudio", "config": {"base_url": "http://real:1/v1"}}

    assert normalize_db_model_config(cfg)["base_url"] == "http://real:1/v1"


def test_env_prefix_sanitises_odd_provider_names(monkeypatch):
    monkeypatch.setenv("AWS_BEDROCK_API_BASE", "http://bedrock:8080/v1")

    assert normalize_db_model_config({"provider": "aws-bedrock"})["base_url"] == (
        "http://bedrock:8080/v1"
    )


# --------------------------------------------------------------------------
# scalar fields
# --------------------------------------------------------------------------


def test_temperature_percent_is_scaled():
    assert normalize_db_model_config({"temperature": 70})["temperature"] == pytest.approx(0.7)
    assert normalize_db_model_config({"temperature": 35})["temperature"] == pytest.approx(0.35)


def test_temperature_defaults_to_seventy_percent():
    assert normalize_db_model_config({})["temperature"] == pytest.approx(0.7)


def test_non_numeric_temperature_degrades_gracefully():
    assert normalize_db_model_config({"temperature": "hot"})["temperature"] == pytest.approx(0.7)


def test_api_key_defaults_to_dummy():
    assert normalize_db_model_config({})["api_key"] == DEFAULT_API_KEY
    assert normalize_db_model_config({"api_key": None})["api_key"] == DEFAULT_API_KEY
    assert normalize_db_model_config({"api_key": ""})["api_key"] == DEFAULT_API_KEY


def test_real_api_key_is_kept():
    assert normalize_db_model_config({"api_key": "sk-live"})["api_key"] == "sk-live"


def test_model_name_reads_both_aliases():
    assert normalize_db_model_config({"model": "qwen3"})["model_name"] == "qwen3"
    assert normalize_db_model_config({"model_name": "llama3"})["model_name"] == "llama3"
    # postgres_adapter emits both; "model" wins, matching the /start handler.
    both = {"model": "from-model", "model_name": "from-model-name"}
    assert normalize_db_model_config(both)["model_name"] == "from-model"


def test_scalar_passthrough_and_defaults():
    cfg = normalize_db_model_config({"max_tokens": 4096, "timeout": 30})
    assert cfg["max_tokens"] == 4096
    assert cfg["timeout"] == 30

    defaults = normalize_db_model_config({})
    assert defaults["max_tokens"] == DEFAULT_MAX_TOKENS
    assert defaults["timeout"] == DEFAULT_TIMEOUT
    assert defaults["provider"] == "custom"
    assert defaults["model_name"] == ""


# --------------------------------------------------------------------------
# contract / robustness
# --------------------------------------------------------------------------


def test_output_keys_match_the_start_handler_mapping():
    """Parity guard: no key may be added or dropped by the shared helper."""
    assert set(normalize_db_model_config({"provider": "x"})) == EXPECTED_KEYS


def test_handles_none_and_non_dicts():
    assert set(normalize_db_model_config(None)) == EXPECTED_KEYS
    assert set(normalize_db_model_config("garbage")) == EXPECTED_KEYS


def test_postgres_adapter_shape_loses_nothing(qa_finding_b_payload):
    """End-to-end shape of the QA report: nested base_url must survive."""
    result = normalize_db_model_config(qa_finding_b_payload)

    assert result["base_url"] == "http://10.0.0.5:18000/v1"
    assert result["model_name"] == "Qwen3-Coder-30B"
    assert result["api_key"] == "dummy"  # adapter returned api_key=None
    assert result["provider"] == "lmstudio"
