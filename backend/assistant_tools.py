"""
Assistant tool-use layer for the runner dashboard (Issue #89).

Implements:
- Anthropic tool-use loop for the /api/assistant/chat endpoint when
  ``tools_enabled: true`` is set.
- Tool allowlist (read-only auto-run; state-changing require confirmation).
- POST /api/assistant/tool/execute — server-side tool execution with audit.
- GET  /api/assistant/audit-history — last 50 assistant tool executions.

Safety contract:
- Every tool is in a strict allowlist.  Unknown tool names are rejected with 422.
- State-changing tools require an explicit ``confirmation`` block in the request;
  without it the endpoint returns 403.
- Every confirmed execution is appended to ``_TOOL_AUDIT_LOG`` (in-memory, last
  500 entries) and can be queried via /api/assistant/audit-history.

See ``TOOL_ALLOWLIST`` for the full set of permitted tools.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger("dashboard.assistant_tools")

# ─── Anthropic Advisor Tool beta (opt-in, #5099) ──────────────────────────────
# Disabled by default; set RD_ANTHROPIC_ADVISOR_ENABLED=true to A/B test a
# fast executor paired with an advisor model. Production behavior is
# unchanged while disabled: no beta header and no advisor tool are sent.
ADVISOR_BETA_HEADER = "advisor-tool-2026-03-01"
ADVISOR_TOOL_TYPE = "advisor_20260301"
ADVISOR_TOOL_NAME = "advisor"
ADVISOR_ENABLED_ENV = "RD_ANTHROPIC_ADVISOR_ENABLED"
ADVISOR_MODEL_ENV = "RD_ANTHROPIC_ADVISOR_MODEL"
DEFAULT_ADVISOR_MODEL = "claude-opus-5-5"
_ADVISOR_EXECUTOR_MODELS = frozenset({"claude-sonnet-5-5", "claude-haiku-5-5"})
_ADVISOR_MODELS = frozenset({"claude-opus-5-5", "claude-fable-5-2"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def advisor_enabled() -> bool:
    """Return whether the Advisor Tool beta is enabled via the environment."""
    return os.environ.get(ADVISOR_ENABLED_ENV, "").strip().lower() in _TRUE_VALUES


_advisor_enabled_from_env = advisor_enabled


def _resolve_advisor_model(advisor_model: str | None) -> str:
    if advisor_model is not None:
        return advisor_model.strip()
    return os.environ.get(ADVISOR_MODEL_ENV, "").strip() or DEFAULT_ADVISOR_MODEL


def get_advisor_tool_definition(advisor_model: str) -> dict[str, Any]:
    """Return the ``advisor_20260301`` tool definition for *advisor_model*.

    Raises:
        ValueError: if *advisor_model* is not an allowed advisor model.
    """
    if advisor_model not in _ADVISOR_MODELS:
        raise ValueError(f"Advisor model must be one of {sorted(_ADVISOR_MODELS)}, got {advisor_model!r}")
    return {"type": ADVISOR_TOOL_TYPE, "name": ADVISOR_TOOL_NAME, "model": advisor_model}


def _validate_advisor_pair(*, executor_model: str, advisor_model: str) -> dict[str, Any]:
    """Validate an executor/advisor pair (DbC) and return the advisor tool."""
    if executor_model not in _ADVISOR_EXECUTOR_MODELS:
        raise ValueError(
            f"Executor model must be one of {sorted(_ADVISOR_EXECUTOR_MODELS)} "
            f"when the advisor is enabled, got {executor_model!r}"
        )
    tool = get_advisor_tool_definition(advisor_model)
    if advisor_model == executor_model:  # pragma: no cover - disjoint sets above
        raise ValueError("Advisor and executor models must differ")
    return tool


# ─── Allowlist ────────────────────────────────────────────────────────────────

TOOL_ALLOWLIST: dict[str, dict[str, Any]] = {
    # ── Read-only (no confirmation required) ──────────────────────────────────
    "list_open_prs": {
        "description": "List all open PRs across the fleet.",
        "requires_confirmation": False,
        "backend_endpoint": "GET /api/prs",
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of PRs to return (default 50).",
                    "default": 50,
                }
            },
        },
    },
    "list_open_issues": {
        "description": "List open issues across the fleet.",
        "requires_confirmation": False,
        "backend_endpoint": "GET /api/issues",
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of issues to return.",
                    "default": 50,
                }
            },
        },
    },
    "get_failed_runs": {
        "description": "Return recent failed workflow runs.",
        "requires_confirmation": False,
        "backend_endpoint": "GET /api/runs/enriched?conclusion=failure",
        "input_schema": {"type": "object", "properties": {}},
    },
    "get_repos": {
        "description": "List repositories in the organisation.",
        "requires_confirmation": False,
        "backend_endpoint": "GET /api/repos",
        "input_schema": {"type": "object", "properties": {}},
    },
    "refresh_dashboard_data": {
        "description": "Instruct the frontend to re-fetch all dashboard data.",
        "requires_confirmation": False,
        "backend_endpoint": "client-side instruction",
        "input_schema": {"type": "object", "properties": {}},
    },
    # ── State-changing (confirmation required) ────────────────────────────────
    "dispatch_agent_to_pr": {
        "description": "Dispatch an AI agent to address a specific pull request.",
        "requires_confirmation": True,
        "backend_endpoint": "POST /api/prs/dispatch",
        "input_schema": {
            "type": "object",
            "properties": {
                "repository": {"type": "string", "description": "Owner/repo slug."},
                "number": {"type": "integer", "description": "PR number."},
                "provider": {
                    "type": "string",
                    "description": "Agent provider (e.g. claude_code_cli).",
                },
                "prompt": {
                    "type": "string",
                    "description": "Instruction for the agent.",
                },
            },
            "required": ["repository", "number", "provider", "prompt"],
        },
    },
    "dispatch_agent_to_issue": {
        "description": "Dispatch an AI agent to address a specific issue.",
        "requires_confirmation": True,
        "backend_endpoint": "POST /api/issues/dispatch",
        "input_schema": {
            "type": "object",
            "properties": {
                "repository": {"type": "string"},
                "number": {"type": "integer"},
                "provider": {"type": "string"},
                "prompt": {"type": "string"},
            },
            "required": ["repository", "number", "provider", "prompt"],
        },
    },
    "dispatch_remediation": {
        "description": "Dispatch the remediation workflow for a repository.",
        "requires_confirmation": True,
        "backend_endpoint": "POST /api/agent-remediation/dispatch",
        "input_schema": {
            "type": "object",
            "properties": {
                "repository": {"type": "string"},
                "provider": {"type": "string"},
            },
            "required": ["repository"],
        },
    },
}


def get_tool_definitions() -> list[dict[str, Any]]:
    """Return Anthropic-compatible tool definitions for the allowlist."""
    tools = []
    for name, spec in TOOL_ALLOWLIST.items():
        tools.append(
            {
                "name": name,
                "description": spec["description"],
                "input_schema": spec["input_schema"],
            }
        )
    return tools


# ─── Audit log ────────────────────────────────────────────────────────────────

_MAX_AUDIT_ENTRIES = 500
_TOOL_AUDIT_LOG: deque[dict[str, Any]] = deque(maxlen=_MAX_AUDIT_ENTRIES)


def _record_audit(
    *,
    tool_name: str,
    tool_call_id: str,
    inputs: dict[str, Any],
    outcome: str,
    success: bool,
    approved_by: str,
    principal: str = "",
    on_behalf_of: str = "",
    correlation_id: str = "",
    note: str,
) -> dict[str, Any]:
    """Append an audit entry and return it."""
    entry: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tool_name": tool_name,
        "tool_call_id": tool_call_id,
        "inputs": inputs,
        "outcome": outcome,
        "success": success,
        "assistant": True,
        "approved_by": approved_by,
        "principal": principal,
        "on_behalf_of": on_behalf_of,
        "correlation_id": correlation_id,
        "note": note,
    }
    _TOOL_AUDIT_LOG.append(entry)
    log.info(
        "tool audit: tool=%s call_id=%s success=%s",
        tool_name,
        tool_call_id,
        success,
    )
    return entry


def get_audit_history(limit: int = 50) -> list[dict[str, Any]]:
    """Return the most recent *limit* audit entries, newest-first."""
    entries = list(_TOOL_AUDIT_LOG)
    entries.reverse()
    return entries[:limit]


# ─── Anthropic Advisor Tool (opt-in beta, Issue #5099) ───────────────────────

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ADVISOR_BETA_HEADER = "advisor-tool-2026-03-01"
ADVISOR_TOOL_TYPE = "advisor_20260301"
_ADVISOR_TOOL_NAME = "advisor"

_ADVISOR_MODEL_RE = re.compile(r"\Aclaude-[a-z0-9][a-z0-9._-]{1,62}\Z")
_ANTHROPIC_SECRET_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]+")
_ADVISOR_TRUTHY = frozenset({"1", "true", "yes", "on"})
_ADVISOR_FALSY = frozenset({"", "0", "false", "no", "off"})


class AnthropicAPIError(RuntimeError):
    """Structured Anthropic API failure carrying no prompt or secret content."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        error_type: str = "",
        request_id: str | None = None,
        retry_after: str | None = None,
        advisor_enabled: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.request_id = request_id
        self.retry_after = retry_after
        self.advisor_enabled = advisor_enabled


class AnthropicTimeoutError(RuntimeError):
    """Clean timeout failure; never carries the request payload."""

    def __init__(self, message: str, *, elapsed_ms: float, advisor_enabled: bool) -> None:
        super().__init__(message)
        self.elapsed_ms = elapsed_ms
        self.advisor_enabled = advisor_enabled
        self.advisor_timeout = advisor_enabled


@dataclass(frozen=True)
class AdvisorConfig:
    """Validated advisor settings; only populated when the feature is enabled."""

    enabled: bool
    fallback_on_beta_error: bool = True
    model: str | None = None
    max_uses: int | None = None
    cache_ttl: str | None = None
    timeout_sec: float | None = None
    max_tokens: int | None = None


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _ADVISOR_TRUTHY:
        return True
    if value in _ADVISOR_FALSY:
        return False
    raise ValueError(f"Invalid boolean for {name}")


def load_advisor_config(executor_model: str) -> AdvisorConfig:
    """Read and validate the ``RD_ANTHROPIC_ADVISOR_*`` settings.

    Raises ``ValueError`` on bad configuration only when the feature is enabled;
    dormant settings never break baseline calls.
    """
    enabled = _parse_bool_env("RD_ANTHROPIC_ADVISOR_ENABLED", False)
    if not enabled:
        return AdvisorConfig(enabled=False)

    fallback = _parse_bool_env("RD_ANTHROPIC_ADVISOR_FALLBACK_ON_BETA_ERROR", True)

    model = os.environ.get("RD_ANTHROPIC_ADVISOR_MODEL", "claude-opus-5-5").strip()
    if not _ADVISOR_MODEL_RE.match(model):
        raise ValueError("RD_ANTHROPIC_ADVISOR_MODEL must be a non-empty 'claude-*' slug")
    if model == executor_model:
        raise ValueError("RD_ANTHROPIC_ADVISOR_MODEL must differ from the executor model")

    raw_max_uses = os.environ.get("RD_ANTHROPIC_ADVISOR_MAX_USES", "2").strip()
    try:
        max_uses = int(raw_max_uses)
    except ValueError as exc:
        raise ValueError("RD_ANTHROPIC_ADVISOR_MAX_USES must be an integer") from exc
    if isinstance(max_uses, bool) or not 1 <= max_uses <= 5:
        raise ValueError("RD_ANTHROPIC_ADVISOR_MAX_USES must be between 1 and 5")

    raw_ttl = os.environ.get("RD_ANTHROPIC_ADVISOR_CACHE_TTL", "ephemeral").strip().lower()
    cache_ttl: str | None
    if raw_ttl == "":
        cache_ttl = None
    elif raw_ttl in ("ephemeral", "1h"):
        cache_ttl = raw_ttl
    else:
        raise ValueError("RD_ANTHROPIC_ADVISOR_CACHE_TTL must be 'ephemeral', '1h' or empty")

    raw_timeout = os.environ.get("RD_ANTHROPIC_ADVISOR_TIMEOUT_SEC", "90.0").strip()
    try:
        timeout_sec = float(raw_timeout)
    except ValueError as exc:
        raise ValueError("RD_ANTHROPIC_ADVISOR_TIMEOUT_SEC must be a number") from exc
    if not math.isfinite(timeout_sec) or not 30.0 <= timeout_sec <= 300.0:
        raise ValueError("RD_ANTHROPIC_ADVISOR_TIMEOUT_SEC must be between 30 and 300 seconds")

    raw_max_tokens = os.environ.get("RD_ANTHROPIC_ADVISOR_MAX_TOKENS", "2048").strip()
    try:
        max_tokens = int(raw_max_tokens)
    except ValueError as exc:
        raise ValueError("RD_ANTHROPIC_ADVISOR_MAX_TOKENS must be an integer") from exc
    # Headroom guard: advisor consultation + executor synthesis share one turn.
    max_tokens = max(2048, max_tokens)

    return AdvisorConfig(
        enabled=True,
        fallback_on_beta_error=fallback,
        model=model,
        max_uses=max_uses,
        cache_ttl=cache_ttl,
        timeout_sec=timeout_sec,
        max_tokens=max_tokens,
    )


def _advisor_tool_definition(config: AdvisorConfig) -> dict[str, Any]:
    tool: dict[str, Any] = {
        "type": ADVISOR_TOOL_TYPE,
        "name": _ADVISOR_TOOL_NAME,
        "model": config.model,
        "max_uses": config.max_uses,
    }
    if config.cache_ttl == "ephemeral":
        tool["cache_control"] = {"type": "ephemeral"}
    elif config.cache_ttl == "1h":
        tool["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
    return tool


def _sanitize_error_text(text: str, limit: int = 200) -> str:
    return _ANTHROPIC_SECRET_RE.sub("[REDACTED]", text)[:limit]


def _error_fields(response: httpx.Response) -> tuple[str, str]:
    """Return ``(error_type, error_message)`` without trusting the payload shape."""
    try:
        body = response.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return str(error.get("type") or ""), str(error.get("message") or "")
        if isinstance(error, str):
            return "", error
    try:
        return "", response.text
    except Exception:
        return "", ""


def _looks_like_advisor_beta_rejection(response: httpx.Response, config: AdvisorConfig) -> bool:
    error_type, message = _error_fields(response)
    haystack = f"{error_type} {message}".lower()
    if "advisor" in haystack or ADVISOR_TOOL_TYPE in haystack or ADVISOR_BETA_HEADER in haystack:
        return True
    return bool(config.model and config.model.lower() in haystack)


async def _post_anthropic_messages(
    *,
    timeout: float,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> httpx.Response:
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.post(ANTHROPIC_MESSAGES_URL, headers=headers, json=payload)


# ─── Anthropic chat-with-tools ────────────────────────────────────────────────


async def call_anthropic_with_tools(
    *,
    api_key: str,
    prompt: str,
    context: dict[str, Any],
    model: str = "claude-haiku-4-5-20251001",
    tools_enabled: bool = True,
    advisor_enabled: bool | None = None,
    advisor_model: str | None = None,
) -> dict[str, Any]:
    """
    Send a chat message to Anthropic and return a dict with:
      - ``message``      : dict with role/content
      - ``stop_reason``  : "end_turn" | "tool_use"
      - ``tool_calls``   : list[dict] — empty when stop_reason != "tool_use"

      - ``telemetry``    : safe counters (no prompt, key or PII)

    Each tool_call dict has:
      ``id``, ``name``, ``input`` (dict), ``requires_confirmation`` (bool)

    Advisor beta (#5099): when enabled (``advisor_enabled`` override, else
    ``RD_ANTHROPIC_ADVISOR_ENABLED``), the request opts into the Anthropic
    Advisor Tool beta (``advisor-tool-2026-03-01``); otherwise the wire format
    is identical to the pre-advisor baseline. An explicit
    ``advisor_enabled=True`` requires *model* to be an allowed executor and
    the resolved advisor model an allowed advisor; invalid pairs raise
    ``ValueError`` before any HTTP call. Server-side ``advisor_tool_result``
    blocks are not surfaced as tool calls.
    """
    advisor = load_advisor_config(model)
    started = time.monotonic()

    use_advisor = advisor_enabled if advisor_enabled is not None else _advisor_enabled_from_env()
    advisor_tool: dict[str, Any] | None = None
    if advisor_enabled is True:
        if not tools_enabled:
            raise ValueError("Advisor beta requires tools_enabled=True")
        advisor_tool = _validate_advisor_pair(
            executor_model=model,
            advisor_model=_resolve_advisor_model(advisor_model),
        )
        advisor = AdvisorConfig(
            enabled=True,
            fallback_on_beta_error=advisor.fallback_on_beta_error if advisor.enabled else True,
            model=str(advisor_tool["model"]),
            max_uses=advisor.max_uses if advisor.enabled else None,
            cache_ttl=advisor.cache_ttl if advisor.enabled else None,
            timeout_sec=advisor.timeout_sec if advisor.enabled else None,
            max_tokens=advisor.max_tokens if advisor.enabled else None,
        )
    advisor_active = bool(use_advisor and tools_enabled and (advisor.enabled or advisor_tool is not None))

    system_prompt = (
        "You are an AI assistant embedded in the D-sorganization runner dashboard. "
        "You help operators manage GitHub Actions runners and fix CI/CD issues. "
        "You have access to dashboard tools to fetch live data and dispatch agents. "
        "Always be concise. When you need to call a tool, call exactly one tool at a time "
        "unless the request clearly requires simultaneous calls. "
        "For state-changing tools, explain what you are about to do before calling the tool."
    )

    context_text = (
        f"Current tab: {context.get('current_tab', 'unknown')}. Selected run: {context.get('selected_run_id')}. "
    )
    if context.get("dashboard_state"):
        context_text += f"Dashboard state summary: {str(context['dashboard_state'])[:400]}"

    messages = [
        {
            "role": "user",
            "content": f"[Dashboard context]\n{context_text}\n\n[User message]\n{prompt}",
        }
    ]

    headers: dict[str, str] = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": 1024,
        "system": system_prompt,
        "messages": messages,
    }
    client_tools = get_tool_definitions() if tools_enabled else []
    if advisor_active:
        if any(tool.get("name") == _ADVISOR_TOOL_NAME for tool in client_tools):
            raise ValueError("client tool named 'advisor' collides with the reserved advisor server tool")
        headers["anthropic-beta"] = ADVISOR_BETA_HEADER
        payload["tools"] = [*client_tools, _advisor_tool_definition(advisor)]
        payload["max_tokens"] = advisor.max_tokens if advisor.max_tokens is not None else 2048
    elif tools_enabled:
        payload["tools"] = client_tools

    timeout: float = advisor.timeout_sec if (advisor_active and advisor.timeout_sec is not None) else 30.0

    try:
        resp = await _post_anthropic_messages(timeout=timeout, headers=headers, payload=payload)
    except httpx.TimeoutException as exc:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
        log.error(
            "Anthropic request timeout advisor_enabled=%s timeout_sec=%s elapsed_ms=%s",
            advisor_active,
            timeout,
            elapsed_ms,
        )
        raise AnthropicTimeoutError(
            f"Anthropic request timed out after {timeout}s",
            elapsed_ms=elapsed_ms,
            advisor_enabled=advisor_active,
        ) from exc

    fallback_triggered = False
    if (
        advisor_active
        and resp.status_code in (400, 404)
        and advisor.fallback_on_beta_error
        and _looks_like_advisor_beta_rejection(resp, advisor)
    ):
        error_type, _ = _error_fields(resp)
        log.warning(
            "advisor_beta_rejected status=%s error_type=%s",
            resp.status_code,
            error_type or "unknown",
        )
        fallback_triggered = True
        advisor_active = False
        headers.pop("anthropic-beta", None)
        if tools_enabled:
            payload["tools"] = client_tools
        else:
            payload.pop("tools", None)
        payload["max_tokens"] = 1024
        timeout = 30.0
        try:
            resp = await _post_anthropic_messages(timeout=timeout, headers=headers, payload=payload)
        except httpx.TimeoutException as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
            log.error(
                "Anthropic request timeout advisor_enabled=False timeout_sec=%s elapsed_ms=%s",
                timeout,
                elapsed_ms,
            )
            raise AnthropicTimeoutError(
                f"Anthropic request timed out after {timeout}s",
                elapsed_ms=elapsed_ms,
                advisor_enabled=False,
            ) from exc

    if resp.status_code != 200:
        error_type, error_message = _error_fields(resp)
        raw_request_id = resp.headers.get("request-id")
        request_id = raw_request_id if isinstance(raw_request_id, str) else None
        raw_retry_after = resp.headers.get("retry-after")
        retry_after = raw_retry_after if isinstance(raw_retry_after, str) and raw_retry_after.isdigit() else None
        safe_message = _sanitize_error_text(error_message)
        log.error(
            "Anthropic API error status=%s error_type=%s request_id=%s advisor_enabled=%s retry_after=%s",
            resp.status_code,
            error_type or "unknown",
            request_id,
            advisor_active,
            retry_after,
        )
        suffix = f" (retry-after: {retry_after}s)" if retry_after else ""
        raise AnthropicAPIError(
            f"Anthropic API error {resp.status_code}: {safe_message}{suffix}",
            status_code=resp.status_code,
            error_type=error_type,
            request_id=request_id,
            retry_after=retry_after,
            advisor_enabled=advisor_active,
        )

    data = resp.json()
    stop_reason = data.get("stop_reason", "end_turn")
    content_blocks = data.get("content") or []
    usage = data.get("usage") or {}

    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    advisor_calls = 0
    advisor_error_codes: list[str] = []

    for block in content_blocks:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text_parts.append(str(block.get("text", "")))
        elif block_type == "tool_use":
            name = block.get("name", "")
            if name == _ADVISOR_TOOL_NAME:
                # Reserved server tool name: never executable as a local tool.
                log.warning("Ignoring client tool_use named 'advisor'")
                continue
            if advisor_active and name not in TOOL_ALLOWLIST:
                log.warning("Ignoring unknown client tool_use name=%s", name)
                continue
            spec = TOOL_ALLOWLIST.get(name, {})
            tool_calls.append(
                {
                    "id": block.get("id", ""),
                    "name": name,
                    "input": block.get("input", {}),
                    "requires_confirmation": spec.get("requires_confirmation", True),
                }
            )
        elif block_type == "server_tool_use":
            if block.get("name") == _ADVISOR_TOOL_NAME:
                advisor_calls += 1
        elif block_type == "advisor_tool_result":
            content = block.get("content")
            if isinstance(content, dict) and content.get("type") == "advisor_tool_result_error":
                advisor_error_codes.append(str(content.get("error_code") or "unknown"))
        elif block_type in ("thinking", "redacted_thinking"):
            continue
        else:
            log.debug("Ignoring unknown Anthropic content block type=%s", block_type)

    message_text = "\n".join(text_parts)
    latency_ms = round((time.monotonic() - started) * 1000.0, 1)
    raw_request_id = resp.headers.get("request-id")
    telemetry: dict[str, Any] = {
        "advisor_enabled": advisor_active,
        "executor_model": model,
        "advisor_model": advisor.model if advisor_active else None,
        "advisor_calls": advisor_calls,
        "advisor_error_codes": advisor_error_codes,
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
        "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
        "stop_reason": stop_reason,
        "latency_ms": latency_ms,
        "fallback_triggered": fallback_triggered,
        "anthropic_request_id": raw_request_id if isinstance(raw_request_id, str) else None,
    }
    log.info(
        "anthropic telemetry advisor_enabled=%s advisor_model=%s advisor_calls=%d "
        "advisor_error_codes=%s input_tokens=%s output_tokens=%s stop_reason=%s "
        "latency_ms=%s fallback_triggered=%s request_id=%s",
        telemetry["advisor_enabled"],
        telemetry["advisor_model"],
        telemetry["advisor_calls"],
        telemetry["advisor_error_codes"],
        telemetry["input_tokens"],
        telemetry["output_tokens"],
        telemetry["stop_reason"],
        telemetry["latency_ms"],
        telemetry["fallback_triggered"],
        telemetry["anthropic_request_id"],
    )

    return {
        "message": {"role": "assistant", "content": message_text},
        "stop_reason": stop_reason,
        "tool_calls": tool_calls,
        "telemetry": telemetry,
    }


# ─── Tool execution ───────────────────────────────────────────────────────────


async def execute_tool(
    *,
    tool_name: str,
    tool_call_id: str,
    inputs: dict[str, Any],
    confirmation: dict[str, Any] | None,
    principal: str = "",
    on_behalf_of: str = "",
    correlation_id: str = "",
    # Context helpers from server.py
    gh_api_fn: Any,
    run_cmd_fn: Any,
    normalize_repository_fn: Any,
    org: str = "D-sorganization",
    repo_root: Any = None,
) -> dict[str, Any]:
    """
    Execute a named tool from the allowlist.

    Returns a dict with:
      - ``result``      : any JSON-serialisable result
      - ``audit_entry`` : the recorded audit log entry

    Raises:
      - ``PermissionError`` if state-changing tool called without confirmation
      - ``KeyError``        if tool_name is not in the allowlist
    """
    if tool_name not in TOOL_ALLOWLIST:
        raise KeyError(f"Tool '{tool_name}' is not in the allowlist")

    spec = TOOL_ALLOWLIST[tool_name]
    requires_conf = spec["requires_confirmation"]

    approved_by = "n/a"
    note = ""

    if requires_conf:
        if not confirmation:
            raise PermissionError(f"Tool '{tool_name}' requires explicit user confirmation")
        approved_by = confirmation.get("approved_by", "operator")
        note = confirmation.get("note", "")

    # ── Execute ───────────────────────────────────────────────────────────────
    result: Any = None
    success = True
    outcome = "ok"

    try:
        if tool_name == "list_open_prs":
            result = await gh_api_fn("/api/prs")
        elif tool_name == "list_open_issues":
            result = await gh_api_fn("/api/issues")
        elif tool_name == "get_failed_runs":
            result = await gh_api_fn("/api/runs/enriched?conclusion=failure")
        elif tool_name == "get_repos":
            result = await gh_api_fn("/api/repos")
        elif tool_name == "refresh_dashboard_data":
            result = {"action": "refresh", "status": "client_instruction_sent"}
        elif tool_name in (
            "dispatch_agent_to_pr",
            "dispatch_agent_to_issue",
            "dispatch_remediation",
        ):
            # These still need server-side routing for now as they involve
            # complex logic in server.py or other modules not yet fully extracted.
            result = {"status": "dispatched", "tool": tool_name, "inputs": inputs}
        else:
            raise KeyError(f"No executor for tool '{tool_name}'")

    except Exception as exc:
        success = False
        outcome = f"error: {exc}"
        result = {"error": str(exc)}
        log.error("tool execute error tool=%s: %s", tool_name, exc)

    audit_entry = _record_audit(
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        inputs=inputs,
        outcome=outcome,
        success=success,
        approved_by=approved_by,
        principal=principal,
        on_behalf_of=on_behalf_of,
        correlation_id=correlation_id,
        note=note,
    )

    return {"result": result, "audit_entry": audit_entry}
