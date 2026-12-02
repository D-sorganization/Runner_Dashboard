"""Invariant: delivering a large stdin prompt never blocks the event loop (th_4d15783fb4dd).

``spawn_cli_process`` used to write the whole ``stdin_text`` synchronously on the
event-loop thread, before ``LiveProcessReader`` started draining stdout. A child that
echoes its input fills the stdout pipe, stops reading stdin, and both sides wait on
each other forever while the dashboard's event loop is frozen.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from staff.chat_streaming import LiveProcessReader, spawn_cli_process

from staff import chat_streaming

pytestmark = pytest.mark.unit

# Echo stdin to stdout in small chunks: stdout fills long before stdin is consumed.
_ECHO_CHILD = (
    "import sys\n"
    "while True:\n"
    "    chunk = sys.stdin.read(4096)\n"
    "    if not chunk:\n"
    "        break\n"
    "    sys.stdout.write(chunk)\n"
    "    sys.stdout.flush()\n"
)
_LINE = "x" * 99 + "\n"
_LINE_COUNT = 20_000  # ~2 MB, far larger than any OS pipe buffer
_HEARTBEAT_S = 0.01
_MAX_GAP_S = 1.0
_WATCHDOG_S = 20.0


def test_large_stdin_exchange_keeps_heartbeat_and_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[subprocess.Popen[str]] = []
    real_popen = subprocess.Popen

    def _recording_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(chat_streaming.subprocess, "Popen", _recording_popen)

    beats: list[float] = []
    result: dict[str, Any] = {}

    async def _turn() -> None:
        stop = asyncio.Event()

        async def _heartbeat() -> None:
            while not stop.is_set():
                beats.append(time.monotonic())
                await asyncio.sleep(_HEARTBEAT_S)

        hb = asyncio.create_task(_heartbeat())
        await asyncio.sleep(_HEARTBEAT_S * 3)
        proc = spawn_cli_process(
            cmd=[sys.executable, "-c", _ECHO_CHILD],
            cwd=str(tmp_path),
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            stdin_text=_LINE * _LINE_COUNT,
        )
        reader = LiveProcessReader(proc)
        lines = [line async for line in reader.stream_lines()]
        stop.set()
        await hb
        result["lines"] = lines
        result["returncode"] = reader.returncode

    worker = threading.Thread(target=lambda: asyncio.run(_turn()), daemon=True)
    worker.start()
    worker.join(_WATCHDOG_S)
    deadlocked = worker.is_alive()
    if deadlocked:  # break the deadlock so the worker thread can unwind
        for proc in spawned:
            proc.kill()
        worker.join(10)

    assert not deadlocked, f"stdin/stdout deadlock: turn still running after {_WATCHDOG_S}s"
    gaps = [b - a for a, b in zip(beats, beats[1:], strict=False)]
    assert gaps and max(gaps) < _MAX_GAP_S, f"event loop stalled; max heartbeat gap {max(gaps, default=0):.2f}s"
    assert result["returncode"] == 0
    assert len(result["lines"]) == _LINE_COUNT
    assert "".join(result["lines"]) == _LINE * _LINE_COUNT
