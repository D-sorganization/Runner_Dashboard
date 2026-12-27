"""GET /claims served from the claims read model (#4597, epic #4594).

The default read is a local mirror lookup with no RM subprocess and no GitHub
call, whether or not ``CLAIMS_READ_SOURCE`` is set. The response carries a
freshness contract (``source``, ``as_of``, ``stale``, ``age_sec``). A stale,
slow, or failing read model fails open: ``held`` is ``None`` (never a confirmed
hold), with a jittered ``retry_after_s``. A fresh held row still blocks.
``GET /claims/live`` keeps the explicit live-refresh path, and claim acquisition
stays on the fenced live path.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from coordination import board as board_mod
from coordination import claims, claims_check_cache, claims_read, claims_shadow, service
from coordination.claims_mirror import SOURCE_WEBHOOK, ClaimEvent, get_store, reset_mirror_store
from fastapi.testclient import TestClient

_URL = "/api/coordination/claims?repo=Tools&issue=12"


def _no_github(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("read-model GET /claims must not reach RM/GitHub")


@pytest.fixture()
def mirror(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CLAIMS_MIRROR_DB", str(tmp_path / "mirror.sqlite3"))
    monkeypatch.setenv("CLAIMS_READ_SOURCE", "mirror")
    monkeypatch.setenv("CLAIMS_SHADOW_COMPARE", "off")
    monkeypatch.delenv("CLAIMS_MIRROR_LAG_ALERT_S", raising=False)
    reset_mirror_store()
    claims_check_cache.reset()
    monkeypatch.setattr(claims, "check", _no_github)
    monkeypatch.setattr(claims, "run_module", _no_github)
    monkeypatch.setattr(board_mod, "read_sessions", _no_github)
    monkeypatch.setattr(board_mod, "cached_board_state", lambda: None)
    yield
    reset_mirror_store()
    claims_check_cache.reset()


@pytest.fixture()
def client(mirror: None, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    return open_tailnet_client(monkeypatch)


def test_default_get_uses_the_read_model_without_a_source_flag(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Steady-state GET /claims is the local read model when CLAIMS_READ_SOURCE is unset.

    The response carries the freshness contract and does not call the live
    RM/GitHub check. ``GET /claims/live`` remains the explicit refresh path.
    """
    monkeypatch.setenv("CLAIMS_MIRROR_DB", str(tmp_path / "mirror.sqlite3"))
    monkeypatch.delenv("CLAIMS_READ_SOURCE", raising=False)
    monkeypatch.setenv("CLAIMS_SHADOW_COMPARE", "off")
    monkeypatch.delenv("CLAIMS_MIRROR_LAG_ALERT_S", raising=False)
    reset_mirror_store()
    claims_check_cache.reset()
    live_calls: list[tuple[str, int]] = []

    def live(repo: str, issue: int) -> dict[str, Any]:
        live_calls.append((repo, issue))
        return {"available": True, "held": False, "agent": "", "session": "", "reason": "", "expires_at": None}

    monkeypatch.setattr(service, "check_claim", live)
    monkeypatch.setattr(service, "check_claim_live", live)
    monkeypatch.setattr(board_mod, "read_sessions", _no_github)
    monkeypatch.setattr(board_mod, "cached_board_state", lambda: None)
    try:
        _fresh(held=True)
        from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

        response = open_tailnet_client(monkeypatch).get(_URL)
        assert response.status_code == 200, response.text
        body = response.json()
        assert live_calls == []
        assert body["held"] is True
        assert body["available"] is True
        assert (body["agent"], body["session"]) == ("codex", "codex-12")
        assert body["source"] == "mirror"
        assert body["stale"] is False
        assert str(body["as_of"]).endswith("Z")
        assert isinstance(body["age_sec"], int | float)
        assert 0 <= body["age_sec"] < 60
        assert "fail_open" not in body
    finally:
        reset_mirror_store()
        claims_check_cache.reset()


def _fresh(*, held: bool | None, agent: str = "codex", session: str = "codex-12") -> float:
    now = time.time()
    store = get_store()
    store.note_delivery(now)
    if held is not None:
        store.apply(ClaimEvent("Tools", 12, agent, session, held, now - 30), SOURCE_WEBHOOK, now=now)
    return now


def test_fresh_held_row_blocks_without_github(client: TestClient) -> None:
    _fresh(held=True)
    body = client.get(_URL).json()
    assert body["held"] is True
    assert body["available"] is True
    assert (body["agent"], body["session"]) == ("codex", "codex-12")
    assert body["source"] == "mirror"
    assert body["stale"] is False
    assert body["as_of"].endswith("Z")
    assert 0 <= body["age_sec"] < 60
    assert "fail_open" not in body


def test_fresh_mirror_without_row_is_free(client: TestClient) -> None:
    _fresh(held=None)
    body = client.get(_URL).json()
    assert (body["available"], body["held"], body["stale"]) == (True, False, False)


def test_stale_mirror_fails_open_even_with_held_row(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    store = get_store()
    old = time.time() - 10_000
    store.note_delivery(old)
    store.apply(ClaimEvent("Tools", 12, "codex", "codex-12", True, old), SOURCE_WEBHOOK, now=old)
    monkeypatch.setenv("CLAIMS_READ_RETRY_AFTER_S", "4")
    body = client.get(_URL).json()
    assert body["held"] is None, "a stale read model is never a confirmed hold"
    assert (body["available"], body["stale"], body["fail_open"]) == (False, True, True)
    assert body["age_sec"] > 9_000
    assert 4.0 <= body["retry_after_s"] <= 6.0


def test_never_synced_mirror_fails_open(client: TestClient) -> None:
    body = client.get(_URL).json()
    assert (body["held"], body["fail_open"], body["as_of"], body["age_sec"]) == (None, True, None, None)


def test_read_error_fails_open(mirror: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        raise OSError("disk gone")

    monkeypatch.setattr(claims_read, "get_store", boom)
    body = service.check_claim("Tools", 12)
    assert (body["held"], body["fail_open"]) == (None, True)
    assert "OSError" in body["reason"]


def test_slow_read_fails_open_within_budget(mirror: None, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = threading.Event()

    def hang() -> Any:
        gate.wait(5)
        raise OSError("abandoned read finishes without touching a store another test may have closed")

    monkeypatch.setattr(claims_read, "get_store", hang)
    monkeypatch.setenv("CLAIMS_READ_TIMEOUT_S", "0.05")
    started = time.monotonic()
    try:
        body = service.check_claim("Tools", 12)
    finally:
        gate.set()
    assert time.monotonic() - started < 1.0
    assert (body["held"], body["fail_open"]) == (None, True)
    assert "timeout" in body["reason"]


def test_cached_board_session_still_blocks(mirror: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh(held=None)
    state = {
        "available": True,
        "complete": True,
        "sessions": [{"repo": "Tools", "issue": 12, "agent": "qwen", "session": "q-1", "branch": "qwen/x"}],
    }
    monkeypatch.setattr(board_mod, "cached_board_state", lambda: state)
    body = service.check_claim("Tools", 12)
    assert (body["held"], body["agent"], body["source"]) == (True, "qwen", "mirror")


@pytest.mark.parametrize("operation", [service.check_claim_live, claims_check_cache.invalidate, service.check_claim])
def test_text_key_cannot_read_or_evict_a_numeric_claim(
    mirror: None, monkeypatch: pytest.MonkeyPatch, operation: Any
) -> None:
    """The live cache and mirror service must reject a text key even with a warm cache."""
    monkeypatch.setattr(claims, "check", lambda _r, _i: {"available": True, "held": True})
    assert service.check_claim_live("Tools", 12)["held"] is True
    monkeypatch.setattr(claims, "check", _no_github)
    with pytest.raises(ValueError, match="issue"):
        operation("Tools", "12")
    assert service.check_claim_live("Tools", 12)["held"] is True


def test_live_source_keeps_the_rm_path(mirror: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAIMS_READ_SOURCE", "live")
    monkeypatch.setattr(claims, "check", lambda _r, _i: {"available": True, "held": False})
    body = service.check_claim("Tools", 12)
    assert body["held"] is False
    assert "source" not in body


@pytest.mark.parametrize("token", ["", "Mirror ", "shadow", "nonsense"])
def test_only_an_explicit_mirror_token_cuts_over(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    monkeypatch.setenv("CLAIMS_READ_SOURCE", token)
    assert claims_read.source() == ("mirror" if token.strip().lower() == "mirror" else "live")


def test_live_refresh_route_uses_rm(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claims, "check", lambda _r, _i: {"available": True, "held": True, "agent": "a"})
    body = client.get("/api/coordination/claims/live?repo=Tools&issue=12").json()
    assert (body["held"], body["agent"]) == (True, "a")
    assert "source" not in body


def test_claim_acquisition_stays_on_the_live_fence(mirror: None, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int]] = []

    def fake_claim(repo: str, issue: int, **_kw: Any) -> dict[str, Any]:
        calls.append((repo, issue))
        return {"claimed": True}

    monkeypatch.setattr(claims, "claim", fake_claim)
    monkeypatch.setattr(service, "_bind", lambda *_a, **_k: "codex")
    body = type(
        "B",
        (),
        {"repo": "Tools", "issue": 12, "session": "s", "agent": "codex", "intent": "", "paths": None, "kind": "issue"},
    )
    caller = type("C", (), {"label": "principal:codex"})
    service.claim_issue(body(), caller())  # type: ignore[arg-type]
    assert calls == [("Tools", 12)]


@pytest.mark.asyncio
async def test_shadow_skips_mirror_sourced_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAIMS_SHADOW_COMPARE", "shadow")
    monkeypatch.setenv("CLAIMS_MIRROR_DB", "/nonexistent/never-opened.sqlite3")
    monkeypatch.setattr(claims_shadow, "_read_within", _no_github)
    await claims_shadow.observe("Tools", 12, {"held": True, "source": "mirror"})
