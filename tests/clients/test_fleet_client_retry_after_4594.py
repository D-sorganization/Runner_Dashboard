"""FleetClient.check_claim honours the hub's Retry-After on 503 (#4594 review follow-up 5).

The hub answers an unready ``GET /api/coordination/claims`` with 503 and ``Retry-After``
(default 5 s, ``claims_check_cache``). Before this, the client slept a fixed 0.2-0.6 s,
and because ``request()`` already retried 503 once internally, one ``check_claim`` could
hit the hub four times inside a second: the lockstep herd the cache was built to stop.
"""

from __future__ import annotations

import io
import json
import math
from email.message import Message
from typing import Any

import fleet_client as fc
import pytest
from fleet_client import FleetAPIError, FleetClient
from fleet_fixtures import _clean_fleet_env  # noqa: F401  (autouse env isolation)

_URL = "http://127.0.0.1:9"
_REPO = "Runner_Dashboard"


class _OK:
    def __init__(self, payload: Any) -> None:
        self._data = json.dumps(payload).encode()

    def __enter__(self) -> _OK:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._data


def _http_error(status: int, retry_after: str | None = None) -> fc.urllib.error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    body = io.BytesIO(json.dumps({"detail": {"error": "not ready"}}).encode())
    return fc.urllib.error.HTTPError(_URL, status, "err", headers, body)


class _Script:
    """Feeds ``urlopen`` a fixed sequence of outcomes and counts the calls."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, req: Any, timeout: float | None = None) -> Any:  # noqa: ARG002
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(fc.time, "sleep", recorded.append)
    return recorded


def _client() -> FleetClient:
    return FleetClient(_URL, token="tok", agent="claude", session="claude-1")


def _run(monkeypatch: pytest.MonkeyPatch, outcomes: list[Any]) -> tuple[_Script, Any]:
    script = _Script(outcomes)
    monkeypatch.setattr(fc.urllib.request, "urlopen", script)
    return script, _client().check_claim(_REPO, 42)


def test_503_with_retry_after_waits_at_least_that_long(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    script, result = _run(monkeypatch, [_http_error(503, "2"), _OK({"held": False})])
    assert result == {"held": False}
    assert script.calls == 2
    assert len(sleeps) == 1
    assert 2.0 <= sleeps[0] <= 3.0  # never earlier than asked; jitter spreads the herd


def test_503_twice_hits_hub_exactly_twice_and_raises_with_retry_after(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    script = _Script([_http_error(503, "1"), _http_error(503, "4")])
    monkeypatch.setattr(fc.urllib.request, "urlopen", script)
    with pytest.raises(FleetAPIError) as exc:
        _client().check_claim(_REPO, 42)
    assert script.calls == 2  # not 4: request()'s own 503 retry must not stack on this one
    assert exc.value.status == 503
    assert exc.value.retry_after == pytest.approx(4.0)
    assert len(sleeps) == 1


def test_503_without_retry_after_keeps_short_jitter(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    script, _ = _run(monkeypatch, [_http_error(503), _OK({"held": True})])
    assert script.calls == 2
    assert 0.2 <= sleeps[0] <= 0.6


@pytest.mark.parametrize("raw", ["abc", "", "-5", "nan", "inf", "Wed, 21 Oct 2026 07:28:00 GMT", "1e309"])
def test_unusable_retry_after_falls_back_to_jitter(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float], raw: str
) -> None:
    script, _ = _run(monkeypatch, [_http_error(503, raw), _OK({"held": False})])
    assert script.calls == 2
    assert 0.2 <= sleeps[0] <= 0.6
    assert all(math.isfinite(s) for s in sleeps)


def test_huge_retry_after_is_capped(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    script, _ = _run(monkeypatch, [_http_error(503, "3600"), _OK({"held": False})])
    assert script.calls == 2
    assert sleeps[0] <= fc.CLAIM_RETRY_AFTER_CAP_S
    assert fc.CLAIM_RETRY_AFTER_CAP_S <= 15.0


@pytest.mark.parametrize("status", [400, 403, 404, 409, 500])
def test_non_retryable_status_never_sleeps(monkeypatch: pytest.MonkeyPatch, sleeps: list[float], status: int) -> None:
    script = _Script([_http_error(status, "2")])
    monkeypatch.setattr(fc.urllib.request, "urlopen", script)
    with pytest.raises(FleetAPIError) as exc:
        _client().check_claim(_REPO, 42)
    assert exc.value.status == status
    assert script.calls == 1
    assert sleeps == []


def test_network_error_retries_once_with_jitter(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    script, result = _run(monkeypatch, [fc.urllib.error.URLError("refused"), _OK({"held": False})])
    assert result == {"held": False}
    assert script.calls == 2
    assert 0.2 <= sleeps[0] <= 0.6


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("5", 5.0), ("0", 0.0), (" 7 ", 7.0), ("2.5", 2.5), (None, None), ("abc", None), ("-1", None), ("nan", None)],
)
def test_parse_retry_after(raw: str | None, expected: float | None) -> None:
    assert fc._parse_retry_after(raw) == expected


def test_fleet_api_error_retry_after_defaults_to_none() -> None:
    err = FleetAPIError(503, {"detail": "x"})
    assert err.retry_after is None
    assert err.to_dict() == {"error": "fleet_api_error", "status": 503, "body": {"detail": "x"}}
