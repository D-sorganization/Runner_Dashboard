"""Cross-process sliding-window rate limiter (issue #5042).

The NVIDIA NIM free tier allows 40 requests per minute per API key, and every
lane process on a host shares that key. The limiter that guards a NIM client
therefore has to enforce its budget *across processes*, not just across
threads: the state lives in one file on disk, updated under an OS file lock
that the kernel releases when a process dies.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from staff.cross_process_rate_limit import CrossProcessRateLimiter, RateLimitUnavailable

pytestmark = pytest.mark.unit

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"

# Two independent interpreters share one state file. ``window_seconds`` is an
# hour so no slot can refill mid-test; the budget must therefore split exactly.
_WORKER = """
import json
import sys
from pathlib import Path

from staff.cross_process_rate_limit import CrossProcessRateLimiter

path = Path(sys.argv[1])
limiter = CrossProcessRateLimiter(path, limit=int(sys.argv[2]), window_seconds=3600.0)
allowed = 0
for _ in range(int(sys.argv[3])):
    if limiter.acquire().allowed:
        allowed += 1
print(json.dumps({"allowed": allowed}))
"""


class _Clock:
    """Deterministic monotonic clock for window math."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_contract_rejects_degenerate_budgets(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        CrossProcessRateLimiter(tmp_path / "rate.json", limit=0)
    with pytest.raises(ValueError):
        CrossProcessRateLimiter(tmp_path / "rate.json", limit=20, window_seconds=0.0)
    with pytest.raises(ValueError):
        CrossProcessRateLimiter(tmp_path / "rate.json", limit=-1)


def test_allows_exactly_limit_then_reports_retry_after(tmp_path: Path) -> None:
    clock = _Clock()
    limiter = CrossProcessRateLimiter(tmp_path / "rate.json", limit=3, window_seconds=60.0, clock=clock)

    assert [limiter.acquire().allowed for _ in range(3)] == [True, True, True]

    denied = limiter.acquire()
    assert denied.allowed is False
    assert 0.0 < denied.retry_after <= 60.0


def test_window_slide_releases_slots(tmp_path: Path) -> None:
    state = tmp_path / "rate.json"
    clock = _Clock()
    limiter = CrossProcessRateLimiter(state, limit=1, window_seconds=60.0, clock=clock)

    assert limiter.acquire().allowed is True
    reopened = CrossProcessRateLimiter(state, limit=1, window_seconds=60.0, clock=clock)
    assert reopened.acquire().allowed is False

    clock.advance(60.0)
    fresh = CrossProcessRateLimiter(state, limit=1, window_seconds=60.0, clock=clock)
    assert fresh.acquire().allowed is True


def test_budget_is_shared_by_every_instance_on_the_path(tmp_path: Path) -> None:
    clock = _Clock()
    first = CrossProcessRateLimiter(tmp_path / "rate.json", limit=2, window_seconds=60.0, clock=clock)
    assert first.acquire().allowed is True
    assert first.acquire().allowed is True

    second = CrossProcessRateLimiter(tmp_path / "rate.json", limit=2, window_seconds=60.0, clock=clock)
    assert second.acquire().allowed is False


def test_corrupt_state_fails_closed(tmp_path: Path) -> None:
    state = tmp_path / "rate.json"
    state.write_text("{not json", encoding="utf-8")

    limiter = CrossProcessRateLimiter(state, limit=20)
    with pytest.raises(RateLimitUnavailable):
        limiter.acquire()


def test_two_processes_share_one_budget(tmp_path: Path) -> None:
    state = tmp_path / "rate.json"
    env = {**os.environ, "PYTHONPATH": str(BACKEND_DIR)}

    results = [
        subprocess.run(
            [sys.executable, "-c", _WORKER, str(state), "8", "6"],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        for _ in range(2)
    ]

    for result in results:
        assert result.returncode == 0, result.stderr
    allowed = sum(json.loads(result.stdout)["allowed"] for result in results)
    assert allowed == 8

    stored = json.loads(state.read_text(encoding="utf-8"))
    assert len(stored["events"]) == 8
