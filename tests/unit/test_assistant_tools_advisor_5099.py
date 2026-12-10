"""Advisor Tool beta (Issue #5099) unit tests.

TDD companion for the opt-in Anthropic Advisor Tool integration in
``backend/assistant_tools.py`` (beta header ``advisor-tool-2026-03-01``,
server tool type ``advisor_20260301``).

The default-off contract is the core invariant: with
``RD_ANTHROPIC_ADVISOR_ENABLED`` unset, headers, payload, parsing, timeout budget
and tool dispatch stay identical to the pre-advisor baseline.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from backend import assistant_tools

_ADVISOR_ENV_VARS = (
    "RD_ANTHROPIC_ADVISOR_ENABLED",
    "RD_ANTHROPIC_ADVISOR_MODEL",
    "RD_ANTHROPIC_ADVISOR_MAX_USES",
    "RD_ANTHROPIC_ADVISOR_CACHE_TTL",
    "RD_ANTHROPIC_ADVISOR_TIMEOUT_SEC",
    "RD_ANTHROPIC_ADVISOR_MAX_TOKENS",
    "RD_ANTHROPIC_ADVISOR_FALLBACK_ON_BETA_ERROR",
)


@pytest.fixture(autouse=True)
def _clean_advisor_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ADVISOR_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def capture_anthropic_requests(monkeypatch: pytest.MonkeyPatch):
    """Intercept httpx.AsyncClient and record (headers, json body, timeout)."""
    recorded: list[dict[str, Any]] = []
    responses: list[Any] = []

    def queue_response(
        status_code: int,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> None:
        responses.append(
            httpx.Response(
                status_code=status_code,
                json=payload,
                headers={"request-id": "req_test_5099", **(headers or {})},
            )
        )

    def queue_exception(exc: Exception) -> None:
        responses.append(exc)

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        assert responses, "Unexpected HTTP call with empty mock response queue"
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    real_async_client = httpx.AsyncClient

    class PatchedAsyncClient(real_async_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            recorded.append({"client_timeout": kwargs.get("timeout")})
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    # The implementation imports httpx at module level; bind it here so the
    # fixture also works against a baseline module that lacks that import.
    monkeypatch.setattr(assistant_tools, "httpx", httpx, raising=False)
    monkeypatch.setattr(assistant_tools.httpx, "AsyncClient", PatchedAsyncClient)
    return recorded, queue_response, queue_exception


def _http_requests(recorded: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in recorded if "url" in entry]


def _client_timeouts(recorded: list[dict[str, Any]]) -> list[Any]:
    return [entry["client_timeout"] for entry in recorded if "client_timeout" in entry]


async def _call(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "api_key": "test-key",  # pragma: allowlist secret
        "prompt": "Summarize the fleet",
        "context": {"current_tab": "overview"},
        "model": "claude-sonnet-5-5",
    }
    kwargs.update(overrides)
    return await assistant_tools.call_anthropic_with_tools(**kwargs)


_TEXT_OK: dict[str, Any] = {
    "stop_reason": "end_turn",
    "content": [{"type": "text", "text": "ok"}],
    "usage": {"input_tokens": 10, "output_tokens": 3},
}


# ─── ADV-01: default-off wire parity ──────────────────────────────────────────


async def test_disabled_by_default_wire_parity(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded, queue_response, _ = capture_anthropic_requests
    # Dormant misconfiguration must not break baseline calls while disabled.
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_MODEL", "")
    queue_response(200, _TEXT_OK)

    await _call()

    request = _http_requests(recorded)[0]
    assert "anthropic-beta" not in request["headers"]
    assert all(tool.get("type") != "advisor_20260301" for tool in request["body"]["tools"])
    assert request["body"]["max_tokens"] == 1024
    assert _client_timeouts(recorded) == [30.0]


# ─── ADV-02: invalid configuration fails closed before any HTTP call ─────────


@pytest.mark.parametrize(
    ("env", "executor_model"),
    [
        ({"RD_ANTHROPIC_ADVISOR_ENABLED": "maybe"}, "claude-sonnet-5-5"),
        (
            {"RD_ANTHROPIC_ADVISOR_ENABLED": "true", "RD_ANTHROPIC_ADVISOR_MODEL": ""},
            "claude-sonnet-5-5",
        ),
        (
            {
                "RD_ANTHROPIC_ADVISOR_ENABLED": "true",
                "RD_ANTHROPIC_ADVISOR_MODEL": "not-a-claude-slug",
            },
            "claude-sonnet-5-5",
        ),
        # Default advisor model equals the executor model → self-advising.
        ({"RD_ANTHROPIC_ADVISOR_ENABLED": "true"}, "claude-opus-5-5"),
        (
            {"RD_ANTHROPIC_ADVISOR_ENABLED": "true", "RD_ANTHROPIC_ADVISOR_MAX_USES": "0"},
            "claude-sonnet-5-5",
        ),
        (
            {"RD_ANTHROPIC_ADVISOR_ENABLED": "true", "RD_ANTHROPIC_ADVISOR_MAX_USES": "6"},
            "claude-sonnet-5-5",
        ),
        (
            {"RD_ANTHROPIC_ADVISOR_ENABLED": "true", "RD_ANTHROPIC_ADVISOR_MAX_USES": "true"},
            "claude-sonnet-5-5",
        ),
        (
            {"RD_ANTHROPIC_ADVISOR_ENABLED": "true", "RD_ANTHROPIC_ADVISOR_CACHE_TTL": "24h"},
            "claude-sonnet-5-5",
        ),
        (
            {"RD_ANTHROPIC_ADVISOR_ENABLED": "true", "RD_ANTHROPIC_ADVISOR_TIMEOUT_SEC": "10"},
            "claude-sonnet-5-5",
        ),
        (
            {"RD_ANTHROPIC_ADVISOR_ENABLED": "true", "RD_ANTHROPIC_ADVISOR_TIMEOUT_SEC": "nan"},
            "claude-sonnet-5-5",
        ),
    ],
)
async def test_invalid_config_flags_fail_closed(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    executor_model: str,
) -> None:
    recorded, _, _ = capture_anthropic_requests
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValueError):
        await _call(model=executor_model)

    assert recorded == []


# ─── ADV-03: enabled headers + advisor tool payload ──────────────────────────


async def test_enabled_headers_and_advisor_tool_payload(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded, queue_response, _ = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_MODEL", "claude-opus-5-5")
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_MAX_USES", "2")
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_CACHE_TTL", "ephemeral")
    queue_response(200, _TEXT_OK)

    await _call(model="claude-sonnet-5-5", tools_enabled=True)

    request = _http_requests(recorded)[0]
    assert request["headers"]["anthropic-beta"] == "advisor-tool-2026-03-01"
    tools = request["body"]["tools"]
    for client_tool in assistant_tools.get_tool_definitions():
        assert client_tool in tools
    advisor_entries = [tool for tool in tools if tool.get("type") == "advisor_20260301"]
    assert advisor_entries == [
        {
            "type": "advisor_20260301",
            "name": "advisor",
            "model": "claude-opus-5-5",
            "max_uses": 2,
            "cache_control": {"type": "ephemeral"},
        }
    ]
    assert request["body"]["max_tokens"] >= 2048
    assert _client_timeouts(recorded) == [90.0]


# ─── ADV-04: enabled but tools disabled stays tool-free ──────────────────────


async def test_enabled_suppressed_when_tools_disabled(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded, queue_response, _ = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_response(200, _TEXT_OK)

    await _call(tools_enabled=False)

    request = _http_requests(recorded)[0]
    assert "anthropic-beta" not in request["headers"]
    assert "tools" not in request["body"]
    assert request["body"]["max_tokens"] == 1024
    assert _client_timeouts(recorded) == [30.0]


# ─── ADV-05: server advisor blocks never leak into tool_calls ────────────────


async def test_response_filters_server_advisor_blocks_from_tool_calls(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded, queue_response, _ = capture_anthropic_requests  # noqa: F841
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_response(
        200,
        {
            "id": "msg_01advisor5099",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "stop_reason": "tool_use",
            "content": [
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_01abc",
                    "name": "advisor",
                    "input": {"query": "Should I inspect open PRs before dispatching?"},
                },
                {
                    "type": "advisor_tool_result",
                    "tool_use_id": "srvtoolu_01abc",
                    "content": {
                        "type": "advisor_tool_result",
                        "text": "Check open PRs first to avoid duplicate dispatches.",
                    },
                },
                {
                    "type": "text",
                    "text": "I will check the open pull requests first.",
                },
                {
                    "type": "tool_use",
                    "id": "toolu_01client",
                    "name": "list_open_prs",
                    "input": {"limit": 5},
                },
            ],
            "usage": {"input_tokens": 420, "output_tokens": 95},
        },
    )

    result = await _call(model="claude-sonnet-5-5", tools_enabled=True)

    assert result["message"]["content"] == "I will check the open pull requests first."
    assert [call["name"] for call in result["tool_calls"]] == ["list_open_prs"]
    assert result["tool_calls"][0]["id"] == "toolu_01client"
    assert result["telemetry"]["advisor_calls"] == 1


# ─── ADV-06: spoofed client tool_use named "advisor" is never dispatched ─────


async def test_client_tool_use_named_advisor_is_blocked_by_allowlist(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, queue_response, _ = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_response(
        200,
        {
            "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": "toolu_bad", "name": "advisor", "input": {}}],
        },
    )

    result = await _call(model="claude-sonnet-5-5", tools_enabled=True)

    assert "advisor" not in assistant_tools.TOOL_ALLOWLIST
    assert result["tool_calls"] == []


# ─── ADV-07: advisor_tool_result_error is recorded, turn still completes ────


async def test_advisor_tool_result_error_block_handled_gracefully(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, queue_response, _ = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_response(
        200,
        {
            "stop_reason": "end_turn",
            "content": [
                {
                    "type": "advisor_tool_result",
                    "tool_use_id": "srvtoolu_err",
                    "content": {
                        "type": "advisor_tool_result_error",
                        "error_code": "max_uses_exceeded",
                    },
                },
                {"type": "text", "text": "Final answer without advisor."},
            ],
            "usage": {"input_tokens": 30, "output_tokens": 8},
        },
    )

    result = await _call(model="claude-sonnet-5-5", tools_enabled=True)

    assert result["message"]["content"] == "Final answer without advisor."
    assert result["tool_calls"] == []
    assert result["telemetry"]["advisor_error_codes"] == ["max_uses_exceeded"]


# ─── ADV-08: beta rejection falls back once to a plain call ──────────────────


async def test_http_400_beta_rejection_falls_back_once_without_advisor(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded, queue_response, _ = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_response(
        400,
        {
            "error": {
                "type": "invalid_request_error",
                "message": "Unexpected beta header: advisor-tool-2026-03-01",
            }
        },
    )
    queue_response(200, _TEXT_OK)

    result = await _call(model="claude-sonnet-5-5", tools_enabled=True)

    requests = _http_requests(recorded)
    assert len(requests) == 2
    assert "anthropic-beta" not in requests[1]["headers"]
    assert all(tool.get("type") != "advisor_20260301" for tool in requests[1]["body"]["tools"])
    assert requests[1]["body"]["max_tokens"] == 1024
    assert _client_timeouts(recorded) == [90.0, 30.0]
    assert result["telemetry"]["fallback_triggered"] is True


# ─── ADV-09: non-beta 400 never retries ──────────────────────────────────────


async def test_http_400_non_beta_error_does_not_retry(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded, queue_response, _ = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_response(
        400,
        {
            "error": {
                "type": "invalid_request_error",
                "message": "messages: field required",
            }
        },
    )

    with pytest.raises(RuntimeError):
        await _call(model="claude-sonnet-5-5", tools_enabled=True)

    assert len(_http_requests(recorded)) == 1


# ─── ADV-10: 429 / 5xx / timeout paths ───────────────────────────────────────


@pytest.mark.parametrize(
    ("status_code", "headers"),
    [(429, {"Retry-After": "5"}), (503, {})],
)
async def test_http_429_and_5xx_paths(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    headers: dict[str, str],
) -> None:
    recorded, queue_response, _ = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_response(status_code, {"error": {"type": "overloaded_error", "message": "upstream"}}, headers)

    with pytest.raises(assistant_tools.AnthropicAPIError) as exc_info:
        await _call(model="claude-sonnet-5-5", tools_enabled=True)

    assert exc_info.value.status_code == status_code
    assert exc_info.value.advisor_enabled is True
    if status_code == 429:
        assert exc_info.value.retry_after == "5"
    assert len(_http_requests(recorded)) == 1


async def test_timeout_path(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded, _, queue_exception = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_exception(httpx.ReadTimeout("read timed out"))

    with pytest.raises(assistant_tools.AnthropicTimeoutError) as exc_info:
        await _call(model="claude-sonnet-5-5", tools_enabled=True)

    assert exc_info.value.advisor_timeout is True
    assert len(_http_requests(recorded)) == 1


# ─── ADV-11: logs and exceptions never leak secrets or PII ───────────────────


async def test_logs_never_leak_api_key_or_pii(
    capture_anthropic_requests: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, queue_response, _ = capture_anthropic_requests
    monkeypatch.setenv("RD_ANTHROPIC_ADVISOR_ENABLED", "true")
    queue_response(
        401,
        {
            "error": {
                "type": "authentication_error",
                "message": "Invalid x-api-key sk-ant-api03-SECRET999",
            }
        },
    )
    caplog.set_level(logging.DEBUG)

    with pytest.raises(RuntimeError) as exc_info:
        await _call(
            api_key="sk-ant-api03-SECRET999",  # pragma: allowlist secret
            prompt="SSN 123-45-6789",
            context={"dashboard_state": "private_ctx_xyz"},
            model="claude-sonnet-5-5",
        )

    combined = caplog.text + str(exc_info.value)
    assert "sk-ant-api03-SECRET999" not in combined
    assert "123-45-6789" not in combined
    assert "private_ctx_xyz" not in combined
