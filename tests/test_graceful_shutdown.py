"""#4750 regression: SIGTERM must terminate runner-dashboard.service in <5 s, not 90 s.

The auto-deploy stall had three parts: uvicorn waited forever on open SSE/WS
connections (``timeout_graceful_shutdown`` unset), the shutdown event closed
only the pooled HTTP clients, and RM ``agent_communicate`` children
(``run_argv``, 120 s write timeout) held worker threads hostage — so systemd
escalated SIGTERM to SIGKILL. Pins the contract of
``backend/graceful_shutdown.py`` (bounded task sweep, child termination, hook
budget and isolation, late-registration) and ends with a real SIGTERM -> exit
< 5 s test on the booted app (POSIX).
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import importlib
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SIGTERM_EXIT_BUDGET_SECONDS = 5.0

graceful_shutdown = importlib.import_module("graceful_shutdown")


@pytest.fixture(autouse=True)
def _isolate_registry():
    graceful_shutdown.reset_state()
    yield
    graceful_shutdown.reset_state()


@pytest.mark.unit
async def test_startup_capture_tracks_only_tasks_spawned_inside_the_window() -> None:
    outside = asyncio.create_task(asyncio.sleep(300))
    try:
        graceful_shutdown.begin_task_capture()
        first = asyncio.create_task(asyncio.sleep(300))
        second = asyncio.create_task(asyncio.sleep(300))
        await asyncio.sleep(0)
        graceful_shutdown.end_task_capture()

        assert graceful_shutdown.tracked_task_count() == 2
        report = await graceful_shutdown.shutdown_all(grace=2.0)

        assert first.cancelled() and second.cancelled()
        assert not outside.done()
        assert report["tasks_cancelled"] == 2
        assert report["tasks_pending"] == 0
    finally:
        outside.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await outside


@pytest.mark.unit
async def test_shutdown_all_returns_within_budget_even_when_a_task_ignores_cancellation() -> None:
    async def zombie() -> None:
        swallowed = 0
        while True:
            try:
                await asyncio.sleep(300)
            except asyncio.CancelledError:
                swallowed += 1
                if swallowed >= 3:
                    raise

    graceful_shutdown.begin_task_capture()
    stuck = asyncio.create_task(zombie())
    await asyncio.sleep(0)
    graceful_shutdown.end_task_capture()

    started = time.monotonic()
    report = await graceful_shutdown.shutdown_all(grace=0.5)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, f"shutdown sweep overran its grace budget: {elapsed:.2f}s"
    assert report["tasks_pending"] == 1

    for _ in range(10):
        if stuck.done():
            break
        stuck.cancel()
        await asyncio.sleep(0.02)
    with contextlib.suppress(asyncio.CancelledError):
        await stuck


@pytest.mark.unit
def test_terminate_live_processes_kills_tracked_children() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    try:
        graceful_shutdown.track_process(proc)
        assert graceful_shutdown.live_process_count() == 1

        killed = graceful_shutdown.terminate_live_processes(kill_wait=1.0)

        assert killed == 1
        assert proc.poll() is not None
        assert graceful_shutdown.live_process_count() == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.unit
def test_shutdown_unblocks_a_caller_stuck_in_run_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer stuck in ``run_module`` returns as soon as the sweep kills its child."""
    from coordination.rm_scripts import run_module

    monkeypatch.setenv("STAFF_RM_PYTHON", sys.executable)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "__init__.py").write_text("", encoding="utf-8")
    (scripts_dir / "slow_lane.py").write_text("import time\n\ntime.sleep(120)\n", encoding="utf-8")

    box: dict[str, Any] = {}

    def caller() -> None:
        box["result"] = run_module("slow_lane", root=tmp_path, timeout=60)

    thread = threading.Thread(target=caller)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and graceful_shutdown.live_process_count() == 0:
            time.sleep(0.02)
        assert graceful_shutdown.live_process_count() == 1, "run_module must register its child"

        graceful_shutdown.terminate_live_processes(kill_wait=1.0)
        thread.join(timeout=5.0)

        assert not thread.is_alive(), "caller thread stayed hostage after the child was killed"
        assert box["result"].rc != 0
        assert graceful_shutdown.live_process_count() == 0
    finally:
        if thread.is_alive():
            pytest.fail("run_module caller never returned even after process sweep")


@pytest.mark.unit
async def test_hooks_get_a_bounded_timeout_and_failures_do_not_abort_the_sweep() -> None:
    calls: list[tuple[str, float]] = []

    def good(timeout: float) -> None:
        calls.append(("good", timeout))

    def bad(_timeout: float) -> None:
        raise RuntimeError("boom")

    def late(_timeout: float) -> None:
        calls.append(("late", _timeout))

    graceful_shutdown.register_shutdown_hook("good", good)
    graceful_shutdown.register_shutdown_hook("bad", bad)
    graceful_shutdown.register_shutdown_hook("late", late)

    report = await graceful_shutdown.shutdown_all(grace=2.0)

    assert {name for name, _timeout in calls} == {"good", "late"}
    assert all(0 < timeout <= 2.0 for _name, timeout in calls)
    assert report["hook_errors"].get("bad") == "boom"


@pytest.mark.unit
def test_grace_default_and_cap_never_exceed_five_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(graceful_shutdown.GRACE_ENV, raising=False)
    assert 0 < graceful_shutdown.configured_grace_seconds() <= 5.0

    monkeypatch.setenv(graceful_shutdown.GRACE_ENV, "30")
    assert graceful_shutdown.configured_grace_seconds() <= 5.0

    monkeypatch.setenv(graceful_shutdown.GRACE_ENV, "not-a-number")
    assert graceful_shutdown.configured_grace_seconds() == pytest.approx(
        graceful_shutdown.DEFAULT_GRACE_SECONDS
    )


@pytest.mark.unit
async def test_hook_registered_after_the_sweep_is_fired_immediately() -> None:
    """The late-registration contract that closes the SIGTERM-vs-bootstrap race (#4750).

    A component whose bootstrap thread finishes after the sweep (staff
    scheduler, review-arm) registers its stop hook then; registering while
    shutting down must invoke it once, bounded, instead of letting it run.
    """
    await graceful_shutdown.shutdown_all(grace=0.5)
    assert graceful_shutdown.is_shutting_down()

    calls: list[float] = []
    thread = threading.Thread(target=lambda: graceful_shutdown.register_shutdown_hook("late", calls.append))
    thread.start()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert calls and 0 < calls[0] <= graceful_shutdown.HOOK_TIMEOUT_SECONDS


@pytest.mark.integration
async def test_app_shutdown_sweeps_startup_tasks_and_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUNNER_DASHBOARD_DEMO", raising=False)
    import dashboard_config
    import server
    from fastapi.testclient import TestClient

    # Skip leader election (its /run/user lock paths are POSIX-only) but keep
    # the startup background loops that the sweep must cancel.
    monkeypatch.setattr(dashboard_config, "LIGHTWEIGHT_STARTUP", True)

    hook_calls: list[float] = []
    graceful_shutdown.register_shutdown_hook("probe", hook_calls.append)

    client = TestClient(server.app, raise_server_exceptions=False)
    started = time.monotonic()
    with client:
        assert graceful_shutdown.tracked_task_count() > 0, "startup must register its background loops"
    sweep_elapsed = time.monotonic() - started

    report = graceful_shutdown.last_report()
    assert report, "the app shutdown event must run the graceful sweep"
    assert report["tasks_cancelled"] >= 1
    assert hook_calls, "registered hooks must run from the app lifespan shutdown"
    assert sweep_elapsed < SIGTERM_EXIT_BUDGET_SECONDS


HARNESS_SOURCE = '''
"""Boot the real dashboard app with one open-ended SSE route, same wiring as __main__."""
import asyncio
import os
import sys
from pathlib import Path

repo = Path(os.environ["RD_REPO_ROOT"])
sys.path.insert(0, str(repo / "backend"))
sys.path.insert(0, str(repo))

import server  # noqa: E402
import uvicorn  # noqa: E402
from starlette.responses import StreamingResponse  # noqa: E402


@server.app.get("/_sigterm_test/stream")
async def _stream() -> StreamingResponse:
    async def gen():
        while True:
            yield "data: tick\\n\\n"
            await asyncio.sleep(0.2)

    return StreamingResponse(gen(), media_type="text/event-stream")


# server.py registers the SPA catch-all LAST; reorder so the probe route wins.
server.app.router.routes.insert(0, server.app.router.routes.pop())

# Read the knob from production code so the test pins what server.py actually uses.
_cfg = server._read_uvicorn_env_config()
uvicorn.run(
    server.asgi_app,
    host="127.0.0.1",
    port=int(os.environ["DASHBOARD_PORT"]),
    log_level="info",
    **({"timeout_graceful_shutdown": _cfg["timeout_graceful_shutdown"]} if "timeout_graceful_shutdown" in _cfg else {}),
)
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.mark.integration
@pytest.mark.requires_posix
@pytest.mark.skipif(os.name != "posix", reason="SIGTERM graceful semantics require POSIX signals")
def test_sigterm_terminates_the_booted_dashboard_in_under_five_seconds(tmp_path: Path) -> None:
    port = _free_port()
    harness = tmp_path / "sigterm_harness.py"
    harness.write_text(HARNESS_SOURCE, encoding="utf-8")
    config_dir = tmp_path / "rd-config"
    config_dir.mkdir()
    env = {
        **os.environ,
        "RD_REPO_ROOT": str(REPO_ROOT),
        "DASHBOARD_PORT": str(port),
        "DASHBOARD_HOST": "127.0.0.1",
        "RUNNER_DASHBOARD_CONFIG_DIR": str(config_dir),
        "FLEET_GH_ENV_FILE": str(config_dir / "fleet-gh-env"),
    }
    env.pop("MACHINE_REGISTRY_PATH", None)  # inherit the shipped stub, not an operator box
    log_path = tmp_path / "server.log"
    with log_path.open("wb") as log_file:
        proc = subprocess.Popen(
            [sys.executable, str(harness)],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        stream: http.client.HTTPConnection | None = None
        try:
            deadline = time.monotonic() + 120.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    pytest.fail(f"dashboard harness died during boot:\n{log_path.read_text('utf-8', 'replace')[-3000:]}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                        break
                except OSError:
                    time.sleep(0.25)
            else:
                pytest.fail("dashboard did not start listening within 120 s")

            # An in-flight streaming connection is exactly what wedged the old shutdown.
            stream = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            stream.request("GET", "/_sigterm_test/stream")
            response = stream.getresponse()
            assert "text/event-stream" in (response.getheader("content-type") or ""), (
                "SSE probe route must stream, not fall through to the SPA catch-all"
            )
            assert response.read(1), "SSE stream must have started before SIGTERM is sent"

            sent_at = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            try:
                rc = proc.wait(timeout=SIGTERM_EXIT_BUDGET_SECONDS)
            except subprocess.TimeoutExpired:
                pytest.fail(
                    "SIGTERM did not terminate the dashboard within "
                    f"{SIGTERM_EXIT_BUDGET_SECONDS}s (the #4750 hang): "
                    f"\n{log_path.read_text('utf-8', 'replace')[-3000:]}"
                )
            elapsed = time.monotonic() - sent_at

            tail = log_path.read_text("utf-8", "replace")
            # uvicorn >=0.46 re-raises the handled SIGTERM after a fully graceful
            # shutdown; older versions return 0. What must never happen again is
            # the process still being alive at the budget (old: SIGKILL at 90 s).
            assert rc in (0, -int(signal.SIGTERM)), f"unexpected exit code {rc}\n{tail[-3000:]}"
            assert elapsed < SIGTERM_EXIT_BUDGET_SECONDS
            assert "graceful shutdown sweep finished" in tail, f"lifespan shutdown did not run:\n{tail[-3000:]}"
            assert "Finished server process" in tail, f"uvicorn did not complete graceful shutdown:\n{tail[-3000:]}"
            with contextlib.suppress(OSError):
                response.read(1)  # connection must be torn down with the process
        finally:
            if stream is not None:
                stream.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
