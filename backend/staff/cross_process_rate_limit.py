"""Sliding-window request budget shared by every process on a host (issue #5042).

The NVIDIA NIM free tier allows 40 requests per minute per API key, and every
lane process on a node shares one key. An in-process token bucket cannot see
its siblings' calls, so the budget lives in a single JSON file on disk and is
updated while holding an OS file lock: ``flock`` on POSIX, ``msvcrt.locking``
on Windows. The kernel releases the lock when a holder dies, so a crashed lane
cannot wedge the budget.

Contract:
    * ``limit`` whole requests are admitted per rolling ``window_seconds``.
    * A denial reports ``retry_after`` — the time until the oldest admitted
      request leaves the window.
    * A corrupt or unreadable state file (or a lock that cannot be taken
      within ``lock_timeout_seconds``) raises :class:`RateLimitUnavailable`;
      callers fail closed rather than letting traffic through unmetered.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fcntl_compat import fcntl

log = logging.getLogger("dashboard.staff.cross_process_rate_limit")

DEFAULT_WINDOW_SECONDS = 60.0
DEFAULT_LOCK_TIMEOUT_SECONDS = 2.0
_LOCK_POLL_SECONDS = 0.01


class RateLimitUnavailable(RuntimeError):
    """The shared budget could not be read or locked; the caller must fail closed."""


@dataclass(frozen=True, slots=True)
class RateDecision:
    """Outcome of one :meth:`CrossProcessRateLimiter.acquire` call."""

    allowed: bool
    retry_after: float


def _lock_fd(fd: int) -> bool:
    """Try to take an exclusive lock on ``fd``; ``True`` when this process holds it."""
    if os.name == "nt":
        import msvcrt

        handle: Any = msvcrt
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            handle.locking(fd, handle.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    if fcntl is None:  # pragma: no cover - only reachable on a non-POSIX, non-Windows host
        raise RateLimitUnavailable("no file locking primitive on this platform")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock_fd(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle: Any = msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            handle.locking(fd, handle.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def _exclusive(lock_path: Path, timeout_seconds: float) -> Iterator[None]:
    """Hold the sidecar lock for one read-modify-write of the budget file."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise RateLimitUnavailable(f"cannot open rate-limit lock {lock_path}: {exc}") from exc

    deadline = time.monotonic() + timeout_seconds
    try:
        while not _lock_fd(fd):
            if time.monotonic() >= deadline:
                raise RateLimitUnavailable(f"timed out waiting for rate-limit lock {lock_path}")
            time.sleep(_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            _unlock_fd(fd)
    finally:
        os.close(fd)


class CrossProcessRateLimiter:
    """Admit at most ``limit`` calls per rolling window across all processes."""

    def __init__(
        self,
        state_path: Path,
        *,
        limit: int,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        clock: Callable[[], float] | None = None,
        lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        if not window_seconds > 0.0:
            raise ValueError("window_seconds must be positive")
        if not lock_timeout_seconds > 0.0:
            raise ValueError("lock_timeout_seconds must be positive")
        self.state_path = Path(state_path)
        self.limit = limit
        self.window_seconds = float(window_seconds)
        self.lock_timeout_seconds = float(lock_timeout_seconds)
        self._clock = clock or time.time

    @property
    def lock_path(self) -> Path:
        """Stable sidecar; the budget file itself is replaced atomically."""
        return self.state_path.with_name(f"{self.state_path.name}.lock")

    def acquire(self) -> RateDecision:
        """Consume one slot of the shared budget, or report when the next frees up."""
        with _exclusive(self.lock_path, self.lock_timeout_seconds):
            now = self._clock()
            events = self._live_events(now)
            if len(events) >= self.limit:
                retry_after = max(0.0, self.window_seconds - (now - events[0]))
                self._write(events)
                return RateDecision(allowed=False, retry_after=retry_after)
            events.append(now)
            self._write(events)
            return RateDecision(allowed=True, retry_after=0.0)

    def _live_events(self, now: float) -> list[float]:
        raw = self._read()
        return sorted(value for value in raw if now - value < self.window_seconds)

    def _read(self) -> list[float]:
        try:
            text = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise RateLimitUnavailable(f"cannot read rate-limit state {self.state_path}: {exc}") from exc
        if not text.strip():
            return []
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise RateLimitUnavailable(f"corrupt rate-limit state {self.state_path}: {exc}") from exc
        events = payload.get("events") if isinstance(payload, dict) else None
        if not isinstance(events, list) or not all(isinstance(value, (int, float)) for value in events):
            raise RateLimitUnavailable(f"corrupt rate-limit state {self.state_path}: bad events list")
        return [float(value) for value in events]

    def _write(self, events: list[float]) -> None:
        temporary = self.state_path.with_name(f"{self.state_path.name}.{os.getpid()}.tmp")
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps({"events": events}), encoding="utf-8")
            os.replace(temporary, self.state_path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise RateLimitUnavailable(f"cannot write rate-limit state {self.state_path}: {exc}") from exc
