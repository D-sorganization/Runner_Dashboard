"""NVIDIA NIM client, budgeted across every process on the host (issue #5042).

NIM serves an OpenAI-compatible ``/chat/completions`` endpoint. The free tier
allows 40 requests per minute per API key and the whole node shares one key,
so every call first takes a slot from
:class:`staff.cross_process_rate_limit.CrossProcessRateLimiter`. The cap is
fixed at :data:`NIM_MAX_RPM` (20, half the tier) and can only be lowered:
``NVIDIA_NIM_RPM_LIMIT`` above 20 is clamped, never honoured.

Enabling is explicit and double-gated, mirroring the DeepSeek route: the host
must set ``STAFF_NVIDIA_NIM_ENABLED=true`` *and* supply ``NVIDIA_NIM_API_KEY``.
Without both, :func:`nim_configured` is ``False`` and calls fail closed.

Contract:
    * :func:`chat_completion` returns the decoded JSON response body.
    * :func:`complete_text` returns ``choices[0].message.content``.
    * A denied slot raises :class:`NimRateLimited` *before* any HTTP request.
    * Transport failures, non-2xx responses and malformed bodies raise
      :class:`NimRequestError`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from staff.cross_process_rate_limit import (
    CrossProcessRateLimiter,
    RateLimitUnavailable,
)

NIM_DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"
NIM_DEFAULT_MODEL = "meta/llama-3.3-70b-instruct"
NIM_MAX_RPM = 20
NIM_DEFAULT_TIMEOUT_SECONDS = 120.0

_ENABLED_ENV = "STAFF_NVIDIA_NIM_ENABLED"
_KEY_ENV = "NVIDIA_NIM_API_KEY"
_BASE_URL_ENV = "NVIDIA_NIM_BASE_URL"
_MODEL_ENV = "NVIDIA_NIM_MODEL"
_RPM_ENV = "NVIDIA_NIM_RPM_LIMIT"
_STATE_ENV = "NVIDIA_NIM_RATE_STATE"
_CONFIG_DIR_ENV = "RUNNER_DASHBOARD_CONFIG_DIR"
_STATE_FILENAME = "nvidia_nim_rate.json"


class NimNotConfigured(ValueError):
    """The route is not explicitly enabled or has no credential."""


class NimRateLimited(RuntimeError):
    """The shared per-minute budget refused a slot; no request was sent."""

    def __init__(self, retry_after: float) -> None:
        self.retry_after = max(0.0, float(retry_after))
        super().__init__(f"NVIDIA NIM budget exhausted; retry in {self.retry_after:.1f}s.")


class NimRequestError(RuntimeError):
    """The endpoint failed, replied non-2xx, or returned an unusable body."""


def _source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def nim_api_key(env: Mapping[str, str] | None = None) -> str:
    return _source(env).get(_KEY_ENV, "").strip()


def nim_base_url(env: Mapping[str, str] | None = None) -> str:
    configured = _source(env).get(_BASE_URL_ENV, "").strip().rstrip("/")
    return configured or NIM_DEFAULT_BASE_URL


def nim_model(env: Mapping[str, str] | None = None) -> str:
    return _source(env).get(_MODEL_ENV, "").strip() or NIM_DEFAULT_MODEL


def nim_configured(env: Mapping[str, str] | None = None) -> bool:
    """True only with an explicit enablement flag and a key."""
    source = _source(env)
    enabled = source.get(_ENABLED_ENV, "").strip().lower() == "true"
    return enabled and bool(nim_api_key(source))


def nim_rate_limit_rpm(env: Mapping[str, str] | None = None) -> int:
    """Requests per minute; ``NVIDIA_NIM_RPM_LIMIT`` may lower the 20 RPM cap only."""
    raw = _source(env).get(_RPM_ENV, "").strip()
    try:
        requested = int(raw)
    except ValueError:
        return NIM_MAX_RPM
    if requested < 1:
        return NIM_MAX_RPM
    return min(requested, NIM_MAX_RPM)


def nim_rate_state_path(env: Mapping[str, str] | None = None) -> Path:
    configured = _source(env).get(_STATE_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    config_dir = _source(env).get(_CONFIG_DIR_ENV, "").strip()
    base = Path(config_dir).expanduser() if config_dir else Path("~/.config/runner-dashboard").expanduser()
    return base / _STATE_FILENAME


def nim_limiter(env: Mapping[str, str] | None = None) -> CrossProcessRateLimiter:
    """The node-wide 20 RPM budget shared by every lane process."""
    return CrossProcessRateLimiter(nim_rate_state_path(env), limit=nim_rate_limit_rpm(env))


def _validated_messages(messages: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    if not messages:
        raise ValueError("messages must be a non-empty sequence")
    return [dict(message) for message in messages]


def _post(
    url: str,
    *,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_s: float,
    client: httpx.Client | None,
) -> dict[str, Any]:
    try:
        if client is None:
            with httpx.Client(timeout=timeout_s) as owned:
                response = owned.post(url, json=payload, headers=headers)
        else:
            response = client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPError as exc:
        raise NimRequestError(f"NVIDIA NIM request failed: {exc}") from exc
    except ValueError as exc:
        raise NimRequestError(f"NVIDIA NIM returned an unreadable body: {exc}") from exc
    if not isinstance(body, dict):
        raise NimRequestError("NVIDIA NIM returned a non-object body")
    return body


def chat_completion(
    messages: Sequence[Mapping[str, str]],
    *,
    model: str | None = None,
    limiter: CrossProcessRateLimiter | None = None,
    client: httpx.Client | None = None,
    timeout_s: float = NIM_DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Post one chat completion under the shared budget and return the decoded body."""
    validated = _validated_messages(messages)
    if not nim_configured():
        raise NimNotConfigured("NVIDIA NIM requires STAFF_NVIDIA_NIM_ENABLED=true and NVIDIA_NIM_API_KEY")

    budget = limiter or nim_limiter()
    try:
        decision = budget.acquire()
    except RateLimitUnavailable as exc:
        raise NimRateLimited(budget.window_seconds) from exc
    if not decision.allowed:
        raise NimRateLimited(decision.retry_after)

    payload: dict[str, Any] = {"model": model or nim_model(), "messages": validated}
    headers = {
        "Authorization": f"Bearer {nim_api_key()}",
        "Content-Type": "application/json",
    }
    return _post(
        f"{nim_base_url()}/chat/completions",
        payload=payload,
        headers=headers,
        timeout_s=timeout_s,
        client=client,
    )


def complete_text(
    messages: Sequence[Mapping[str, str]],
    *,
    model: str | None = None,
    limiter: CrossProcessRateLimiter | None = None,
    client: httpx.Client | None = None,
    timeout_s: float = NIM_DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """Return the first choice's assistant message content."""
    body = chat_completion(
        messages,
        model=model,
        limiter=limiter,
        client=client,
        timeout_s=timeout_s,
    )
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise NimRequestError("NVIDIA NIM response has no choices[0].message.content") from exc
    if not isinstance(content, str):
        raise NimRequestError("NVIDIA NIM assistant content is not text")
    return content
