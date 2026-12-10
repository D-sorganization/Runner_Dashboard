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
import os
import time
from collections import deque
from typing import Any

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


# ─── Anthropic prompt caching (Issue #5097) ───────────────────────────────────
# Top-level automatic caching advances breakpoints across multi-turn
# conversations; the explicit 1h TTL on the static system/tools blocks covers
# direct-API sessions that idle >5m between turns (the 5m default would expire).

TOP_LEVEL_CACHE_CONTROL: dict[str, str] = {"type": "ephemeral"}
STATIC_CACHE_CONTROL: dict[str, str] = {"type": "ephemeral", "ttl": "1h"}

ASSISTANT_SYSTEM_PROMPT = (
    "You are an AI assistant embedded in the D-sorganization runner dashboard. "
    "You help operators manage GitHub Actions runners and fix CI/CD issues. "
    "You have access to dashboard tools to fetch live data and dispatch agents. "
    "Always be concise. When you need to call a tool, call exactly one tool at a time "
    "unless the request clearly requires simultaneous calls. "
    "For state-changing tools, explain what you are about to do before calling the tool."
)

HELP_CHAT_SYSTEM_PROMPT = (
    "You are a helpful assistant for a GitHub Actions runner dashboard. "
    "The dashboard has these tabs: Fleet, Queue, History, Machines, Organization, "
    "Heavy Tests, Stats, Reports, Scheduled Workflows, Runner Plan, Local Tools, "
    "Deployment, Remediation, Workflows, Credentials, Assessments, Feature Requests, Maxwell. "
    "Answer concisely in 1-3 sentences. Focus on how to accomplish tasks in the dashboard."
)


def build_anthropic_payload(
    *,
    model: str,
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools_enabled: bool = True,
    max_tokens: int = 1024,
) -> dict[str, Any]:
    """Build an Anthropic Messages payload with static-before-volatile caching.

    Preconditions: non-empty ``model``/``system_prompt``, non-empty ``messages``
    (each a dict with ``role`` and ``content``), positive ``max_tokens``.
    The system block and last tool carry explicit 1h-TTL breakpoints; a
    top-level ephemeral ``cache_control`` enables automatic caching.
    ``system_prompt`` must be static (no per-request volatile values such as
    the current tab) so the cached prefix stays stable across turns.
    """
    if not model or not system_prompt:
        raise ValueError("model and system_prompt must be non-empty")
    if max_tokens <= 0:
        raise ValueError("max_tokens must be positive")
    if not messages or any(not isinstance(m, dict) or "role" not in m or "content" not in m for m in messages):
        raise ValueError("messages must be non-empty dicts with role and content")

    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "cache_control": dict(TOP_LEVEL_CACHE_CONTROL),
        "system": [
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": dict(STATIC_CACHE_CONTROL),
            }
        ],
        "messages": messages,
    }
    if tools_enabled:
        tools = [dict(tool) for tool in get_tool_definitions()]
        if tools:
            tools[-1] = {**tools[-1], "cache_control": dict(STATIC_CACHE_CONTROL)}
        payload["tools"] = tools
    return payload


def build_help_chat_payload(*, question: str, current_tab: str, model: str) -> dict[str, Any]:
    """Build the help-chat payload: static system first, volatile tab last.

    ``current_tab`` is volatile per request, so it is appended to the user
    message after the question instead of being baked into the system prefix.
    """
    if not question:
        raise ValueError("question must be non-empty")
    tab_suffix = f"\n\n[Dashboard context] The user is currently on the '{current_tab}' tab."
    return build_anthropic_payload(
        model=model,
        system_prompt=HELP_CHAT_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": f"{question}{tab_suffix}"}],
        tools_enabled=False,
        max_tokens=200,
    )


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

    Each tool_call dict has:
      ``id``, ``name``, ``input`` (dict), ``requires_confirmation`` (bool)

    Advisor beta (#5099): when enabled (``advisor_enabled`` override, else
    ``RD_ANTHROPIC_ADVISOR_ENABLED``), *model* must be an allowed executor
    and the resolved advisor model an allowed advisor; invalid pairs raise
    ``ValueError`` before any HTTP call. Server-side ``advisor_tool_result``
    blocks are not surfaced as tool calls.
    """
    import httpx  # already a dep of server.py

    use_advisor = advisor_enabled if advisor_enabled is not None else _advisor_enabled_from_env()
    advisor_tool: dict[str, Any] | None = None
    if use_advisor:
        if not tools_enabled:
            raise ValueError("Advisor beta requires tools_enabled=True")
        advisor_tool = _validate_advisor_pair(
            executor_model=model,
            advisor_model=_resolve_advisor_model(advisor_model),
        )

    # Volatile context (current_tab etc.) goes in the user message below,
    # never in the static, cacheable system prefix (Issue #5097).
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

    payload = build_anthropic_payload(
        model=model,
        system_prompt=ASSISTANT_SYSTEM_PROMPT,
        messages=messages,
        tools_enabled=tools_enabled,
    )
    if advisor_tool is not None:
        payload["tools"].append(advisor_tool)

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    if advisor_tool is not None:
        headers["anthropic-beta"] = ADVISOR_BETA_HEADER

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers=headers,
            json=payload,
        )

    if resp.status_code != 200:
        log.error("Anthropic API error %s: %s", resp.status_code, resp.text[:200])
        raise RuntimeError(f"Anthropic API error {resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    stop_reason = data.get("stop_reason", "end_turn")
    content_blocks = data.get("content", [])

    # Extract plain text
    text_blocks = [b["text"] for b in content_blocks if b.get("type") == "text"]
    message_text = "\n".join(text_blocks)

    # Extract tool calls
    tool_use_blocks = [b for b in content_blocks if b.get("type") == "tool_use"]
    tool_calls = []
    for block in tool_use_blocks:
        name = block.get("name", "")
        spec = TOOL_ALLOWLIST.get(name, {})
        tool_calls.append(
            {
                "id": block.get("id", ""),
                "name": name,
                "input": block.get("input", {}),
                "requires_confirmation": spec.get("requires_confirmation", True),
            }
        )

    return {
        "message": {"role": "assistant", "content": message_text},
        "stop_reason": stop_reason,
        "tool_calls": tool_calls,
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
