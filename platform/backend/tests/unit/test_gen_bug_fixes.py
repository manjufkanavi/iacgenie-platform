# SPDX-License-Identifier: MPL-2.0
"""Regression tests for GEN-BUG (kanban t_6ac180d0) fixes."""

import inspect
import io
import logging

import pytest


def test_resolve_coder_llm_target_prefers_model_config_v1():
    from celery_worker import _resolve_coder_llm_target

    endpoint, model, key = _resolve_coder_llm_target(
        {
            "base_url": "http://host.docker.internal:18000/v1",
            "model_name": "unsloth/Qwen4-35B-A3B-MLX-4bit",
            "api_key": "sk-test-local",
        },
        {},
    )
    assert endpoint == "http://host.docker.internal:18000/v1/chat/completions"
    assert model == "unsloth/Qwen4-35B-A3B-MLX-4bit"
    assert key == "sk-test-local"


def test_resolve_coder_llm_target_full_url_passthrough():
    from celery_worker import _resolve_coder_llm_target

    endpoint, _, _ = _resolve_coder_llm_target(
        {"base_url": "http://x:1/v1/chat/completions"}, {}
    )
    assert endpoint == "http://x:1/v1/chat/completions"


def test_resolve_coder_llm_target_falls_back_to_llm_tool():
    from celery_worker import _resolve_coder_llm_target

    endpoint, model, _ = _resolve_coder_llm_target(
        None, {"endpoint": "http://proxy:8080/llm/v1"}
    )
    assert endpoint == "http://proxy:8080/llm/v1/chat/completions"
    assert model == "default"


def test_resolve_coder_llm_target_raises_when_unresolved():
    from celery_worker import _resolve_coder_llm_target

    with pytest.raises(RuntimeError):
        _resolve_coder_llm_target({}, {})


def test_correlation_filter_prevents_formatter_explosion(caplog):
    from modules.agent_executor.logging import _CorrelationFieldFilter

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        logging.Formatter("%(session_id)s|%(build_id)s|%(message)s")
    )
    handler.addFilter(_CorrelationFieldFilter())
    test_logger = logging.getLogger("test.genbug.correlation")
    test_logger.handlers = [handler]
    test_logger.propagate = False
    test_logger.setLevel(logging.INFO)
    test_logger.info("plain-record-must-survive")  # no session_id attr set
    assert "-|-|plain-record-must-survive" in stream.getvalue()


def test_generate_completion_accepts_model_config_kwargs():
    from modules.llm_proxy.service import LLMService

    params = inspect.signature(LLMService.generate_completion).parameters
    for name in ("model_config", "cache_enabled", "rate_limit_enabled"):
        assert name in params, f"generate_completion missing kwarg {name}"


def test_sync_session_terminal_state_maps_failed(monkeypatch):
    import db.adapters.persistence_adapter as pa_module
    from celery_worker import _sync_session_terminal_state

    captured = {}
    monkeypatch.setattr(
        pa_module.persistence_adapter,
        "update_session_status",
        lambda **kw: captured.update(kw),
    )
    _sync_session_terminal_state("sid-1", "failed", "boom")
    assert captured.get("session_id") == "sid-1"
    assert captured.get("status") == "FAILED"
    assert captured.get("error_message") == "boom"


def test_sanitize_hcl_content_cuts_markdown_bold_prose():
    from modules.agent_executor.process_pool import _sanitize_hcl_content

    dirty = 'resource "null_resource" "x" {\n  triggers = {}\n}\n\n**Usage**\n\ntofu apply\n'
    cleaned = _sanitize_hcl_content("main.tf", dirty)
    assert "**Usage**" not in cleaned
    assert cleaned.rstrip().endswith("}")
    # non-.tf files pass through untouched
    assert _sanitize_hcl_content("notes.md", dirty) == dirty


def test_parse_generated_code_sanitizes_trailing_prose():
    from modules.agent_executor.process_pool import _parse_generated_code

    raw = (
        "FILE: main.tf\n"
        'resource "null_resource" "probe" {\n  triggers = {\n    a = "b"\n  }\n}\n'
        "\n**Usage**\n\nterraform init     # downloads provider\n"
    )
    files = _parse_generated_code(raw)
    assert len(files) == 1
    assert files[0]["name"] == "main.tf"
    assert "**Usage**" not in files[0]["content"]
    assert files[0]["content"].rstrip().endswith("}")
