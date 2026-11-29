"""Bounded teardown of lifespan background work on SIGTERM (issue #4750).

``runner-dashboard.service`` hung until systemd's ``TimeoutStopSec`` escalated
SIGTERM to SIGKILL: uvicorn waited forever for open SSE/WS connections, the
app's shutdown event only closed the pooled HTTP clients, and RM
``agent_communicate`` children (``coordination.rm_scripts.run_argv``, 120 s
write timeout) kept worker threads hostage. This module bounds that path:

* ``begin_task_capture`` / ``end_task_capture`` wrap app startup and register
  every asyncio task the startup path spawned, whichever module created it
  (the delta of ``asyncio.all_tasks()``, so no per-site wiring is needed).
* Long-lived components outside the event loop register a shutdown hook when
  they start; each hook is called with the seconds left in its slice of the
  grace budget (and immediately when it registers after the sweep started).
* ``track_process`` registers live RM children. Tasks blocked inside a
  subprocess call cannot be cancelled, so ``terminate_live_processes`` ends
  their process groups (TERM, then KILL) to unblock those threads first.

``shutdown_all`` never waits longer than its grace budget (env
``SHUTDOWN_GRACE_SECONDS``, hard-capped at ``MAX_GRACE_SECONDS``), so a wedged
loop degrades to "cancellation issued, exit proceeds" instead of a SIGKILL.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

GRACE_ENV = "SHUTDOWN_GRACE_SECONDS"
DEFAULT_GRACE_SECONDS = 2.5
MAX_GRACE_SECONDS = 5.0
HOOK_TIMEOUT_SECONDS = 0.7
PROCESS_KILL_WAIT_SECONDS = 0.8

# signal.SIGKILL does not exist on Windows; there terminate() already is a hard kill.
_KILL_SIGNAL = getattr(signal, "SIGKILL", signal.SIGTERM)

ShutdownHook = Callable[[float], None]

_hooks: dict[str, ShutdownHook] = {}
_hooks_lock = threading.Lock()
_processes: set[subprocess.Popen[str]] = set()
_processes_lock = threading.Lock()
_tracked: set[asyncio.Task[Any]] = set()
_baseline: set[asyncio.Task[Any]] | None = None
_shutting_down = False
_last_report: dict[str, Any] = {}


def configured_grace_seconds() -> float:
    """Total shutdown budget from ``SHUTDOWN_GRACE_SECONDS``; never above the 5 s cap."""
    raw = os.environ.get(GRACE_ENV, "").strip()
    value = DEFAULT_GRACE_SECONDS
    if raw:
        try:
            value = float(raw)
        except ValueError:
            log.warning("Invalid %s=%r, falling back to %.1fs", GRACE_ENV, raw, DEFAULT_GRACE_SECONDS)
    return min(MAX_GRACE_SECONDS, max(0.05, value))


def is_shutting_down() -> bool:
    return _shutting_down


def begin_task_capture() -> None:
    """Open the startup window. Pre: a running event loop (called from app startup)."""
    global _baseline, _tracked, _shutting_down
    _tracked = set()
    _shutting_down = False
    _baseline = set(asyncio.all_tasks())


def end_task_capture() -> None:
    """Close the window; every task created inside it is the shutdown sweep's to cancel."""
    global _tracked, _baseline
    if _baseline is None:
        return
    current = asyncio.current_task()
    _tracked = {task for task in asyncio.all_tasks() - _baseline if task is not current}
    _baseline = None


def tracked_task_count() -> int:
    return sum(1 for task in _tracked if not task.done())


def register_shutdown_hook(name: str, hook: ShutdownHook) -> None:
    """Register ``hook(timeout_seconds)`` for the shutdown sweep; re-registration replaces.

    Post: if the sweep already started (e.g. a bootstrap thread finishing after
    SIGTERM), the hook has been invoked once directly, bounded.
    """
    with _hooks_lock:
        _hooks[name] = hook
        late = _shutting_down
    if late:
        _run_hook(name, hook, HOOK_TIMEOUT_SECONDS)


def _run_hook(name: str, hook: ShutdownHook, timeout: float) -> str | None:
    try:
        hook(timeout)
        return None
    except Exception as exc:  # noqa: BLE001 — one failed teardown must not strand the rest
        log.exception("shutdown hook %s failed", name)
        return str(exc)


def track_process(proc: subprocess.Popen[str]) -> None:
    with _processes_lock:
        _processes.add(proc)


def untrack_process(proc: subprocess.Popen[str]) -> None:
    with _processes_lock:
        _processes.discard(proc)


def live_process_count() -> int:
    with _processes_lock:
        return sum(1 for proc in _processes if proc.poll() is None)


def _signal_child(proc: subprocess.Popen[str], sig: int) -> None:
    """Signal the child's whole group when it leads one, else only the child.

    ``rm_scripts.run_argv`` starts its children as session leaders so the
    script and its ``gh`` grandchildren die together; a tracked child that
    shares our process group must never receive a group signal.
    """
    # os.killpg/getpgid exist only on POSIX; getattr keeps this checker-portable.
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    try:
        if killpg is not None and getpgid is not None and getpgid(proc.pid) == proc.pid:
            killpg(proc.pid, sig)
            return
    except OSError:
        return  # already exited between poll and signal
    if sig == _KILL_SIGNAL:
        proc.kill()
    else:
        proc.terminate()


def kill_process_tree(proc: subprocess.Popen[str], *, wait: float = 1.0) -> None:
    """Hard-end a child that outlived its call timeout (replaces subprocess.run's kill)."""
    _signal_child(proc, _KILL_SIGNAL)
    try:
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        log.warning("pid %s survived SIGKILL", proc.pid)


def terminate_live_processes(kill_wait: float = PROCESS_KILL_WAIT_SECONDS) -> int:
    """TERM then KILL every tracked live child; returns how many were swept."""
    with _processes_lock:
        procs = [proc for proc in _processes if proc.poll() is None]
    if not procs:
        return 0
    for proc in procs:
        _signal_child(proc, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, kill_wait)
    while time.monotonic() < deadline and any(proc.poll() is None for proc in procs):
        time.sleep(0.05)
    for proc in procs:
        if proc.poll() is None:
            _signal_child(proc, _KILL_SIGNAL)
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                log.warning("RM child pid %s survived the shutdown SIGKILL", proc.pid)
    with _processes_lock:
        _processes.difference_update(procs)
    log.info("terminated %d live RM script subprocess(es)", len(procs))
    return len(procs)


async def cancel_tracked_tasks(timeout: float) -> tuple[int, int]:
    """Cancel the captured startup tasks; wait at most ``timeout``. Returns (done, pending)."""
    global _tracked
    tasks = [task for task in _tracked if not task.done()]
    _tracked = set()
    for task in tasks:
        task.cancel()
    if not tasks:
        return (0, 0)
    _, pending = await asyncio.wait(tasks, timeout=max(0.01, timeout))
    return (len(tasks) - len(pending), len(pending))


async def shutdown_all(grace: float | None = None) -> dict[str, Any]:
    """Sweep hooks, RM children and startup tasks inside one hard budget."""
    global _shutting_down, _last_report
    with _hooks_lock:
        _shutting_down = True
        hooks = dict(_hooks)
    budget = configured_grace_seconds() if grace is None else min(MAX_GRACE_SECONDS, max(0.05, grace))
    deadline = time.monotonic() + budget
    report: dict[str, Any] = {
        "grace": budget,
        "hooks_ok": [],
        "hook_errors": {},
        "processes_killed": 0,
        "tasks_cancelled": 0,
        "tasks_pending": 0,
    }
    for name, hook in hooks.items():
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            report["hook_errors"][name] = "grace budget exhausted"
            continue
        error = _run_hook(name, hook, min(HOOK_TIMEOUT_SECONDS, remaining))
        if error is None:
            report["hooks_ok"].append(name)
        else:
            report["hook_errors"][name] = error
    report["processes_killed"] = terminate_live_processes(
        kill_wait=min(PROCESS_KILL_WAIT_SECONDS, max(0.0, deadline - time.monotonic()))
    )
    report["tasks_cancelled"], report["tasks_pending"] = await cancel_tracked_tasks(
        max(0.01, deadline - time.monotonic())
    )
    _last_report = report
    log.info(
        "graceful shutdown sweep finished in %.2fs: hooks_ok=%s hook_errors=%s "
        "processes=%d tasks_cancelled=%d tasks_pending=%d",
        budget - max(0.0, deadline - time.monotonic()),
        report["hooks_ok"],
        list(report["hook_errors"]),
        report["processes_killed"],
        report["tasks_cancelled"],
        report["tasks_pending"],
    )
    return dict(report)


def last_report() -> dict[str, Any]:
    return dict(_last_report)


def reset_state() -> None:
    """Tests-only: clear registry state between cases."""
    global _hooks, _processes, _tracked, _baseline, _shutting_down, _last_report
    with _hooks_lock:
        _hooks = {}
    with _processes_lock:
        _processes = set()
    _tracked = set()
    _baseline = None
    _shutting_down = False
    _last_report = {}
