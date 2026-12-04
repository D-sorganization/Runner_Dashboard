"""Read-only shadow compare on GET /claims (#4597, epic #4594).

The live answer stays the GitHub/RM check. The mirror is read beside it, under a
hard timeout, and only logged: parity, freshness, and fail-open timeout/error.
A mirror disagreement, a missing row, or a timed-out read must not change the
HTTP body or turn a GitHub 503 into a mirror answer.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from typing import Any

import pytest
from coordination import service
from coordination.claims_check_cache import ClaimCheckUnavailable
from coordination.claims_mirror import SOURCE_WEBHOOK, ClaimEvent, get_store, reset_mirror_store
from fastapi.testclient import TestClient

_LIVE: dict[str, Any] = {
    "available": True,
    "held": False,
    "agent": "",
    "session": "",
    "reason": "",
    "expires_at": None,
    "as_of": "2026-12-02T18:00:00Z",
    "stale": False,
    "generated_at": "2026-12-02T18:00:00Z",
}


@pytest.fixture()
def client(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("CLAIMS_MIRROR_DB", str(tmp_path / "mirror.sqlite3"))
    monkeypatch.delenv("CLAIMS_SHADOW_COMPARE", raising=False)
    monkeypatch.delenv("CLAIMS_SHADOW_COMPARE_TIMEOUT_S", raising=False)
    reset_mirror_store()
    monkeypatch.setattr(service, "check_claim", lambda _repo, _issue: dict(_LIVE))
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    yield open_tailnet_client(monkeypatch)
    reset_mirror_store()


def _seed(*, held: bool, agent: str, as_of: float, session: str = "codex-12") -> None:
    get_store().apply(ClaimEvent("Tools", 12, agent, session, held, as_of), SOURCE_WEBHOOK, now=as_of)


def _get(client: TestClient) -> Any:
    return client.get("/api/coordination/claims?repo=Tools&issue=12")


def test_shadow_reads_mirror_once_and_logs_disagreement(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    _seed(held=True, agent="codex", as_of=time.time() - 5_000)
    with caplog.at_level(logging.INFO, logger="dashboard.coordination.claims_shadow"):
        body = _get(client).json()
    assert body == _LIVE
    text = caplog.text
    assert "outcome=compared" in text
    assert "parity=false" in text
    assert "mirror_found=true" in text
    assert "github_held=false" in text
    assert "mirror_held=true" in text
    assert "stale=true" in text
    assert "age_sec=" in text
    assert "fail_open=false" in text


def test_shadow_logs_agent_mismatch_without_changing_the_holder(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    live = {**_LIVE, "held": True, "agent": "cursor", "session": "cursor-12"}
    monkeypatch.setattr(service, "check_claim", lambda _repo, _issue: dict(live))
    _seed(held=True, agent="codex", as_of=time.time() - 1.0, session="codex-12")
    with caplog.at_level(logging.INFO, logger="dashboard.coordination.claims_shadow"):
        assert _get(client).json() == live
    assert "parity=false" in caplog.text
    assert "github_held=true" in caplog.text
    assert "mirror_held=true" in caplog.text


def test_shadow_marks_unknown_github_held_incomparable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    live = {**_LIVE, "available": False, "held": None, "reason": "check_agent_claim failed open"}
    monkeypatch.setattr(service, "check_claim", lambda _repo, _issue: dict(live))
    _seed(held=True, agent="codex", as_of=time.time() - 1.0)
    with caplog.at_level(logging.INFO, logger="dashboard.coordination.claims_shadow"):
        assert _get(client).json() == live
    assert "parity=incomparable" in caplog.text
    assert "github_held=none" in caplog.text
    assert "mirror_held=true" in caplog.text


def test_shadow_logs_agreement_and_fresh_row(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    _seed(held=False, agent="", as_of=time.time() - 1.0)
    with caplog.at_level(logging.INFO, logger="dashboard.coordination.claims_shadow"):
        assert _get(client).json() == _LIVE
    assert "parity=true" in caplog.text
    assert "stale=false" in caplog.text
    assert "mirror_found=true" in caplog.text


def test_shadow_logs_missing_mirror_without_rewriting_the_answer(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="dashboard.coordination.claims_shadow"):
        assert _get(client).json() == _LIVE
    assert "parity=missing" in caplog.text
    assert "mirror_found=false" in caplog.text
    assert "stale=none" in caplog.text


def test_shadow_timeout_fail_open_keeps_the_github_body(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("CLAIMS_SHADOW_COMPARE_TIMEOUT_S", "0.05")

    def slow_get(self, repo: str, issue: int) -> dict[str, Any] | None:  # noqa: ARG001
        time.sleep(0.4)
        return {"held": True, "agent": "codex", "session": "x", "as_of": time.time()}

    monkeypatch.setattr("coordination.claims_mirror.ClaimsMirrorStore.get", slow_get)
    started = time.perf_counter()
    with caplog.at_level(logging.INFO, logger="dashboard.coordination.claims_shadow"):
        response = _get(client)
    assert time.perf_counter() - started < 0.25
    assert response.status_code == 200
    assert response.json() == _LIVE
    assert "outcome=timeout" in caplog.text
    assert "fail_open=true" in caplog.text


def test_shadow_read_error_fail_open_omits_the_exception_text(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_get(self, repo: str, issue: int) -> dict[str, Any] | None:  # noqa: ARG001
        raise RuntimeError("db locked secret-path")

    monkeypatch.setattr("coordination.claims_mirror.ClaimsMirrorStore.get", broken_get)
    with caplog.at_level(logging.WARNING, logger="dashboard.coordination.claims_shadow"):
        response = _get(client)
    assert response.status_code == 200
    assert response.json() == _LIVE
    assert "outcome=error" in caplog.text
    assert "fail_open=true" in caplog.text
    assert "error=RuntimeError" in caplog.text
    assert "secret-path" not in caplog.text


def test_shadow_off_does_not_read_the_mirror(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAIMS_SHADOW_COMPARE", "off")
    calls = 0

    def counting_get(self, repo: str, issue: int) -> dict[str, Any] | None:  # noqa: ARG001
        nonlocal calls
        calls += 1
        return None

    monkeypatch.setattr("coordination.claims_mirror.ClaimsMirrorStore.get", counting_get)
    assert _get(client).json() == _LIVE
    assert calls == 0


def test_shadow_does_not_write_or_call_github(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(held=False, agent="", as_of=time.time() - 1.0)
    before = get_store().get("Tools", 12)

    def forbid_github(_path: str) -> None:
        raise AssertionError("shadow compare must not call GitHub")

    monkeypatch.setattr("coordination.gh_cli.gh_api_json", forbid_github)
    assert _get(client).json() == _LIVE
    assert get_store().get("Tools", 12) == before


def test_github_unavailable_stays_503_when_the_mirror_holds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(held=True, agent="codex", as_of=time.time())

    def unavailable(_repo: str, _issue: int) -> dict[str, Any]:
        raise ClaimCheckUnavailable("claim check not ready within request budget and no cached result")

    monkeypatch.setattr(service, "check_claim", unavailable)
    response = _get(client)
    assert response.status_code == 503
    assert "held" not in response.json()
