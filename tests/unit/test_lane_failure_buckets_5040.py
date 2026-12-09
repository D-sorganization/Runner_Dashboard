"""Contract tests for WP8 failure-bucket telemetry over lane exits (#5040).

Dec 8 audit evidence drove the taxonomy: 5 Ollama Cloud sessions died at the
launcher ``--max-wall-time`` kill (exit 55) and 1 at the turn default (exit 53).
Until WP2 ships the launcher exit-code contract, bucket assignment stays a
version-controlled mapping keyed by exit code with a fail-safe catch-all.
"""

from __future__ import annotations

from pathlib import Path

import lane_exit
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lane_exit import LaneExitConfig, LaneExitService, get_service

REPO = Path(__file__).resolve().parents[2]
CANONICAL_BUCKETS = ("wall_time_abort", "turn_limit_abort", "other_failure")


class Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


def _config(**overrides: object) -> LaneExitConfig:
    raw: dict[str, object] = {
        "bearer_token": "test-bearer-token",  # pragma: allowlist secret
        "webhook_url": "http://127.0.0.1:9/openbot",
        "webhook_secret": "test-webhook-secret",  # pragma: allowlist secret
        "enabled": True,
        "shadow_mode": False,
        "debounce_s": 0.0,
        "wake_budget_per_hour": 18,
        "starvation_ttl_s": 300.0,
    }
    raw.update(overrides)
    return LaneExitConfig(**raw)  # type: ignore[arg-type]


def _world(
    tmp_path: Path, **cfg: object
) -> tuple[TestClient, LaneExitService, Clock, list[tuple[str, dict[str, str], bytes]]]:
    sent: list[tuple[str, dict[str, str], bytes]] = []

    def sender(url: str, headers: dict[str, str], body: bytes) -> int:
        sent.append((url, headers, body))
        return 202

    clock = Clock()
    service = LaneExitService(tmp_path / "lane_exit.sqlite3", config=_config(**cfg), clock=clock, sender=sender)
    app = FastAPI()
    app.dependency_overrides[get_service] = lambda: service
    app.include_router(lane_exit.router)
    return TestClient(app), service, clock, sent


_EXIT_BODY: dict[str, object] = {
    "host": "desk",
    "lane_id": "lane-a",
    "provider": "ollama_cloud",
    "run_id": "run-1",
    "exit_code": 0,
    "elapsed_s": 120,
}


def _post(service: LaneExitService, run_id: str, **overrides: object) -> None:
    body = dict(_EXIT_BODY)
    body["run_id"] = run_id
    body.update(overrides)
    decision = service.record_exit(body)
    assert decision["accepted"] is True


@pytest.mark.parametrize(
    ("exit_code", "expected"),
    [
        (0, "success"),
        (55, "wall_time_abort"),
        (53, "turn_limit_abort"),
        (1, "other_failure"),
        (137, "other_failure"),
    ],
)
def test_bucket_for_exit_code_contract(exit_code: int, expected: str) -> None:
    assert lane_exit.bucket_for_exit_code(exit_code) == expected


def test_failure_buckets_aggregate_counts_and_shape(tmp_path: Path) -> None:
    client, service, _clock, _sent = _world(tmp_path)
    _post(service, "w1", exit_code=55, provider="ollama_cloud")
    _post(service, "w2", exit_code=55, provider="ollama_cloud")
    _post(service, "t1", exit_code=53, provider="ollama_cloud")
    _post(service, "o1", exit_code=1, provider="grok")
    _post(service, "s1", exit_code=0, provider="grok")
    _post(service, "s2", exit_code=0, provider="ollama_cloud")

    payload = service.failure_buckets()

    assert set(payload) == {
        "window_hours",
        "computed_at",
        "total_exits",
        "successes",
        "failures",
        "buckets",
        "by_provider",
    }
    assert payload["window_hours"] == 24.0
    assert payload["computed_at"] == "2023-11-14T22:13:20Z"
    assert payload["total_exits"] == 6
    assert payload["successes"] == 2
    assert payload["failures"] == 4
    assert payload["buckets"] == {"wall_time_abort": 2, "turn_limit_abort": 1, "other_failure": 1}
    assert payload["by_provider"] == {
        "grok": {"wall_time_abort": 0, "turn_limit_abort": 0, "other_failure": 1},
        "ollama_cloud": {"wall_time_abort": 2, "turn_limit_abort": 1, "other_failure": 0},
    }
    assert list(payload["by_provider"]) == ["grok", "ollama_cloud"]


def test_failure_buckets_sum_invariant_and_canonical_keys(tmp_path: Path) -> None:
    _client, service, _clock, _sent = _world(tmp_path)
    _post(service, "w1", exit_code=55)
    _post(service, "o1", exit_code=9, provider="agy")

    payload = service.failure_buckets()

    assert set(payload["buckets"]) == set(CANONICAL_BUCKETS)
    assert sum(payload["buckets"].values()) == payload["failures"]
    for provider_buckets in payload["by_provider"].values():
        assert set(provider_buckets) == set(CANONICAL_BUCKETS)


def test_failure_buckets_deduped_exits_count_once(tmp_path: Path) -> None:
    _client, service, _clock, _sent = _world(tmp_path)
    _post(service, "same-run", exit_code=55)
    body = dict(_EXIT_BODY)
    body["run_id"] = "same-run"
    assert service.record_exit(body)["duplicate"] is True

    payload = service.failure_buckets()

    assert payload["total_exits"] == 1
    assert payload["buckets"] == {bucket: 0 for bucket in CANONICAL_BUCKETS} | {"wall_time_abort": 1}


def test_failure_buckets_window_filters_old_exits(tmp_path: Path) -> None:
    client, service, clock, _sent = _world(tmp_path)
    _post(service, "old", exit_code=55, provider="ollama_cloud")
    clock.t += 25 * 3600.0
    _post(service, "fresh", exit_code=53, provider="ollama_cloud")

    payload = service.failure_buckets()

    assert payload["total_exits"] == 1
    assert payload["buckets"] == {"wall_time_abort": 0, "turn_limit_abort": 1, "other_failure": 0}


@pytest.mark.parametrize("window_hours", [0.0, 0, -24.0, 721.0])
def test_failure_buckets_rejects_bad_window(tmp_path: Path, window_hours: float) -> None:
    _client, service, _clock, _sent = _world(tmp_path)
    with pytest.raises(lane_exit.ContractError):
        service.failure_buckets(window_hours)


def test_failure_buckets_endpoint_requires_auth(tmp_path: Path) -> None:
    client, _service, _clock, _sent = _world(tmp_path)
    unauthenticated = client.get("/api/coordination/lane-exit/failure-buckets")
    assert unauthenticated.status_code == 401
    wrong = client.get(
        "/api/coordination/lane-exit/failure-buckets",
        headers={"Authorization": "Bearer nope"},
    )
    assert wrong.status_code == 401


def test_failure_buckets_endpoint_contract(tmp_path: Path) -> None:
    client, service, _clock, _sent = _world(tmp_path)
    _post(service, "w1", exit_code=55, provider="ollama_cloud")
    headers = {"Authorization": "Bearer test-bearer-token"}  # pragma: allowlist secret

    response = client.get("/api/coordination/lane-exit/failure-buckets", headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert payload["failures"] >= 1
    assert sum(payload["buckets"].values()) == payload["failures"]

    shrunk = client.get("/api/coordination/lane-exit/failure-buckets?window_hours=0", headers=headers)
    assert shrunk.status_code == 422
    extended = client.get("/api/coordination/lane-exit/failure-buckets?window_hours=721", headers=headers)
    assert extended.status_code == 422
