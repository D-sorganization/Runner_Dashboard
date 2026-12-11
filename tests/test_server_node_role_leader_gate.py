"""Issue #5138: a ``MACHINE_ROLE=node`` host must not run leader election.

On a node host such as node-b (``MACHINE_ROLE=node``) startup acquired the leader lock, because
nothing else on that machine held it, and then started the hub-only loops
(runner audit, Linear sync, staff scheduler). Those loops shell out to
``check_agent_claim`` and the ``gh`` wrapper (``pwsh mint-gh-token.ps1``),
which starved the 2-core host and timed out ``/api/health``.

Contract pinned here:

* ``node`` never calls ``_acquire_leader_lock`` and starts no leader loop.
* ``hub`` keeps the lock-elected behaviour (no regression).
* ``DASHBOARD_LEADER=1`` stays an explicit operator opt-in on any role.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import ModuleType

import pytest

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


class _Spy:
    """Records calls to the leader-election seams of ``server``."""

    def __init__(self, *, lock_result: bool | type[BaseException] = True) -> None:
        self.lock_calls = 0
        self.leader_starts = 0
        self._lock_result = lock_result

    def acquire_lock(self) -> bool:
        self.lock_calls += 1
        if isinstance(self._lock_result, type):
            raise self._lock_result("no flock")
        return self._lock_result

    def start_leader_tasks(self) -> None:
        self.leader_starts += 1


def _install(monkeypatch: pytest.MonkeyPatch, spy: _Spy, *, role: str, leader_env: str | None) -> ModuleType:
    import server  # noqa: PLC0415

    monkeypatch.setattr(server, "MACHINE_ROLE", role)
    monkeypatch.setattr(server, "_acquire_leader_lock", spy.acquire_lock)
    monkeypatch.setattr(server, "_start_leader_background_tasks", spy.start_leader_tasks)
    if leader_env is None:
        monkeypatch.delenv("DASHBOARD_LEADER", raising=False)
    else:
        monkeypatch.setenv("DASHBOARD_LEADER", leader_env)
    return server


def test_node_role_skips_leader_lock_and_leader_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _Spy()
    server = _install(monkeypatch, spy, role="node", leader_env=None)

    server._start_leader_tasks_if_elected()

    assert spy.lock_calls == 0
    assert spy.leader_starts == 0


def test_node_role_skips_leader_tasks_even_without_flock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The non-POSIX "run as leader without a lock" fallback must not apply to nodes."""
    spy = _Spy(lock_result=ImportError)
    server = _install(monkeypatch, spy, role="node", leader_env=None)

    server._start_leader_tasks_if_elected()

    assert spy.lock_calls == 0
    assert spy.leader_starts == 0


def test_hub_role_starts_leader_tasks_when_lock_acquired(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _Spy(lock_result=True)
    server = _install(monkeypatch, spy, role="hub", leader_env=None)

    server._start_leader_tasks_if_elected()

    assert spy.lock_calls == 1
    assert spy.leader_starts == 1


def test_hub_role_follower_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _Spy(lock_result=False)
    server = _install(monkeypatch, spy, role="hub", leader_env=None)

    server._start_leader_tasks_if_elected()

    assert spy.lock_calls == 1
    assert spy.leader_starts == 0


def test_hub_role_without_flock_runs_as_leader(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _Spy(lock_result=ImportError)
    server = _install(monkeypatch, spy, role="hub", leader_env=None)

    server._start_leader_tasks_if_elected()

    assert spy.leader_starts == 1


def test_explicit_dashboard_leader_opt_in_applies_on_node(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _Spy()
    server = _install(monkeypatch, spy, role="node", leader_env="1")

    server._start_leader_tasks_if_elected()

    assert spy.lock_calls == 0
    assert spy.leader_starts == 1


def test_node_leader_gate_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Calling the gate from a running loop on a node returns at once and spawns no task."""
    spy = _Spy()
    server = _install(monkeypatch, spy, role="node", leader_env=None)

    async def _run() -> int:
        before = len(asyncio.all_tasks())
        server._start_leader_tasks_if_elected()
        # The loop must still be free to serve a concurrent request (e.g. /api/health).
        await asyncio.wait_for(asyncio.sleep(0), timeout=1.0)
        return len(asyncio.all_tasks()) - before

    assert asyncio.run(_run()) == 0
    assert spy.lock_calls == 0
