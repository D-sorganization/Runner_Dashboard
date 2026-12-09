"""NVIDIA NIM client (issue #5042, WP6 of epic #5044).

NIM's OpenAI-compatible endpoint is reached with an operator-supplied key and
is capped at 20 requests per minute — half of the free tier's 40 RPM — because
every lane process on a host shares one key. The cap is enforced by the
cross-process limiter (``staff.cross_process_rate_limit``), never by an
in-process token bucket.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from staff.cross_process_rate_limit import CrossProcessRateLimiter

from staff import nvidia_nim_client as nim

pytestmark = pytest.mark.unit

_KEY = "nvapi-test-key"
_MESSAGES: list[dict[str, str]] = [{"role": "user", "content": "ping"}]


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAFF_NVIDIA_NIM_ENABLED", "true")
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", _KEY)


class _Recorder:
    """MockTransport handler that records requests and replays one response."""

    def __init__(self, status: int = 200, payload: Any | None = None) -> None:
        self.status = status
        self.payload = payload if payload is not None else _ok_payload()
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.payload)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def _ok_payload() -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": "pong"}}]}


def _limiter(tmp_path: Path, limit: int = 20) -> CrossProcessRateLimiter:
    return CrossProcessRateLimiter(tmp_path / "nim-rate.json", limit=limit)


def test_client_fails_closed_without_explicit_enablement(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("STAFF_NVIDIA_NIM_ENABLED", raising=False)
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", _KEY)
    assert nim.nim_configured() is False
    with pytest.raises(nim.NimNotConfigured):
        nim.chat_completion(_MESSAGES, limiter=_limiter(tmp_path))


def test_client_fails_closed_without_a_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("STAFF_NVIDIA_NIM_ENABLED", "true")
    monkeypatch.delenv("NVIDIA_NIM_API_KEY", raising=False)
    assert nim.nim_configured() is False
    with pytest.raises(nim.NimNotConfigured):
        nim.chat_completion(_MESSAGES, limiter=_limiter(tmp_path))


def test_configured_with_flag_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    assert nim.nim_configured() is True
    assert nim.nim_api_key() == _KEY
    assert nim.nim_base_url() == nim.NIM_DEFAULT_BASE_URL
    assert nim.nim_model() == nim.NIM_DEFAULT_MODEL


def test_endpoint_and_model_are_overridable(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    monkeypatch.setenv("NVIDIA_NIM_BASE_URL", "https://nim.example.invalid/v1/")
    monkeypatch.setenv("NVIDIA_NIM_MODEL", "nvidia/custom-model")
    assert nim.nim_base_url() == "https://nim.example.invalid/v1"
    assert nim.nim_model() == "nvidia/custom-model"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, nim.NIM_MAX_RPM),
        ("5", 5),
        ("20", 20),
        ("999", nim.NIM_MAX_RPM),
        ("0", nim.NIM_MAX_RPM),
        ("-3", nim.NIM_MAX_RPM),
        ("twenty", nim.NIM_MAX_RPM),
    ],
)
def test_requests_per_minute_can_only_be_lowered(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: int
) -> None:
    monkeypatch.delenv("NVIDIA_NIM_RPM_LIMIT", raising=False)
    if raw is not None:
        monkeypatch.setenv("NVIDIA_NIM_RPM_LIMIT", raw)
    assert nim.nim_rate_limit_rpm() == expected
    assert nim.NIM_MAX_RPM == 20


def test_chat_completion_posts_openai_shape_with_bearer_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable(monkeypatch)
    recorder = _Recorder()

    payload = nim.chat_completion(_MESSAGES, limiter=_limiter(tmp_path, limit=1), client=recorder.client())

    assert payload == _ok_payload()
    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == f"{nim.NIM_DEFAULT_BASE_URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {_KEY}"
    body = json.loads(request.content)
    assert body["model"] == nim.NIM_DEFAULT_MODEL
    assert body["messages"] == _MESSAGES


def test_complete_text_extracts_the_assistant_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable(monkeypatch)
    recorder = _Recorder()
    text = nim.complete_text(_MESSAGES, limiter=_limiter(tmp_path, limit=1), client=recorder.client())
    assert text == "pong"


def test_exhausted_budget_raises_before_any_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable(monkeypatch)
    recorder = _Recorder()
    limiter = _limiter(tmp_path, limit=1)
    assert limiter.acquire().allowed is True

    with pytest.raises(nim.NimRateLimited) as excinfo:
        nim.chat_completion(_MESSAGES, limiter=limiter, client=recorder.client())

    assert excinfo.value.retry_after > 0.0
    assert recorder.requests == []


def test_http_error_is_reported_as_nim_request_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable(monkeypatch)
    recorder = _Recorder(status=401, payload={"detail": "invalid key"})

    with pytest.raises(nim.NimRequestError):
        nim.chat_completion(_MESSAGES, limiter=_limiter(tmp_path, limit=1), client=recorder.client())


def test_malformed_payload_is_reported_as_nim_request_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable(monkeypatch)
    recorder = _Recorder(payload={"unexpected": True})

    with pytest.raises(nim.NimRequestError):
        nim.complete_text(_MESSAGES, limiter=_limiter(tmp_path, limit=1), client=recorder.client())


def test_transport_failure_is_reported_as_nim_request_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable(monkeypatch)

    def _explode(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = httpx.Client(transport=httpx.MockTransport(_explode))
    with pytest.raises(nim.NimRequestError):
        nim.chat_completion(_MESSAGES, limiter=_limiter(tmp_path, limit=1), client=client)


def test_default_limiter_is_cross_process_and_capped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable(monkeypatch)
    monkeypatch.setenv("NVIDIA_NIM_RATE_STATE", str(tmp_path / "shared.json"))
    monkeypatch.setenv("NVIDIA_NIM_RPM_LIMIT", "500")

    limiter = nim.nim_limiter()
    assert limiter.state_path == tmp_path / "shared.json"
    assert limiter.limit == nim.NIM_MAX_RPM


def test_messages_must_be_a_non_empty_sequence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enable(monkeypatch)
    bad: Sequence[dict[str, str]] = []
    with pytest.raises(ValueError):
        nim.chat_completion(bad, limiter=_limiter(tmp_path, limit=1), client=_Recorder().client())
