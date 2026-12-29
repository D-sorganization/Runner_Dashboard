"""Bounded, persisted CPU/RAM/disk history per fleet host (#5220).

``host_metrics_cache`` keeps one sample and expires it after 90 s, so a sparkline
has nothing to plot. This module keeps a ring buffer per host, fed by the fleet
status aggregate, and writes it to the dashboard state directory so a restart or
deploy keeps the history.

``RUNNER_DASHBOARD_HOST_HISTORY_WINDOW_S`` sets how far back samples are kept and
``RUNNER_DASHBOARD_HOST_HISTORY_INTERVAL_S`` how far apart they are.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from config_schema import atomic_write_json, safe_read_json
from fleet_status_cache import format_sampled_at, host_sampled_at, parse_sampled_at
from host_metrics_cache import state_dir
from typing_extensions import TypedDict

logger = logging.getLogger(__name__)

HISTORY_BASENAME = "host_metric_history.json"
DEFAULT_WINDOW_S = 6 * 3600.0
DEFAULT_INTERVAL_S = 60.0
MAX_SAMPLES_PER_HOST = 10_000
#: Samples may arrive slightly early (timer jitter) and still count as the next interval.
_SPACING_TOLERANCE = 0.9


class HostMetricSample(TypedDict):
    """One reading. ``None`` means the host did not report that metric."""

    sampled_at: str
    cpu_percent: float | None
    ram_percent: float | None
    disk_percent: float | None


def _percent(value: object) -> float | None:
    """Return a finite percentage, or ``None`` for an unknown reading (never a fake 0)."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return round(float(value), 1)


def _sample(at: datetime, cpu: object, ram: object, disk: object) -> HostMetricSample | None:
    readings = (_percent(cpu), _percent(ram), _percent(disk))
    if all(reading is None for reading in readings):
        return None
    return {
        "sampled_at": format_sampled_at(at),
        "cpu_percent": readings[0],
        "ram_percent": readings[1],
        "disk_percent": readings[2],
    }


def _block_percent(record: Mapping[str, Any], block: str) -> object:
    value = record.get(block)
    return value.get("percent") if isinstance(value, dict) else None


class HostMetricHistory:
    """Thread-safe ring buffer of samples per host, persisted at ``path``.

    Preconditions: ``0 < interval_s <= window_s`` and the window holds at most
    ``MAX_SAMPLES_PER_HOST`` samples. ``now`` arguments are timezone-aware.

    Invariants: each host's samples are in time order, spaced by about
    ``interval_s``, and bounded in number. Hosts with no sample left inside the
    window are dropped, so retired hosts do not accumulate.
    """

    def __init__(self, path: Path, *, window_s: float, interval_s: float) -> None:
        if not (math.isfinite(window_s) and 0 < interval_s <= window_s):
            raise ValueError(f"need 0 < interval_s <= window_s, got {interval_s!r} and {window_s!r}")
        self._spacing = timedelta(seconds=interval_s * _SPACING_TOLERANCE)
        capacity = math.floor(window_s / self._spacing.total_seconds()) + 1
        if capacity > MAX_SAMPLES_PER_HOST:
            raise ValueError(f"window holds {capacity} samples per host, limit is {MAX_SAMPLES_PER_HOST}")
        self.window_s = window_s
        self.interval_s = interval_s
        self._path = path
        self._capacity = capacity
        self._lock = threading.Lock()
        self._hosts: dict[str, deque[tuple[datetime, HostMetricSample]]] = {}
        self._load()

    def observe(self, fleet: Mapping[str, Any], *, now: datetime) -> None:
        """Add each host's reading from a fleet-status map, and persist if any was new.

        Offline hosts, records without a sample time, and ``_`` metadata keys leave a
        gap. A sample time ahead of ``now`` is clamped to ``now`` so that a fast host
        clock cannot block later samples.
        """
        with self._lock:
            changed = False
            for host, record in fleet.items():
                if str(host).startswith("_") or not isinstance(record, dict):
                    continue
                if record.get("status") == "offline" or record.get("metrics_stale") is True:
                    continue
                sampled_at = host_sampled_at(record)
                if sampled_at is None:
                    continue
                at = min(sampled_at, now)
                readings = (_block_percent(record, block) for block in ("cpu", "memory", "disk"))
                changed |= self._append(str(host), at, _sample(at, *readings))
            if changed:
                self._prune(now)
                atomic_write_json(self._path, {"hosts": self._as_hosts()})

    def snapshot(self, *, now: datetime) -> dict[str, list[HostMetricSample]]:
        """Return the samples inside the window ending at ``now``, oldest first."""
        with self._lock:
            self._prune(now)
            return self._as_hosts()

    def _append(self, host: str, at: datetime, sample: HostMetricSample | None) -> bool:
        if sample is None:
            return False
        ring = self._hosts.get(host)
        if ring and at - ring[-1][0] < self._spacing:
            return False
        self._hosts.setdefault(host, deque(maxlen=self._capacity)).append((at, sample))
        return True

    def _prune(self, now: datetime) -> None:
        oldest = now - timedelta(seconds=self.window_s)
        for host, ring in list(self._hosts.items()):
            while ring and ring[0][0] < oldest:
                ring.popleft()
            if not ring:
                del self._hosts[host]

    def _as_hosts(self) -> dict[str, list[HostMetricSample]]:
        return {host: [sample for _, sample in ring] for host, ring in self._hosts.items()}

    def _load(self) -> None:
        payload = safe_read_json(self._path, {})
        hosts = payload.get("hosts") if isinstance(payload, dict) else None
        for host, rows in hosts.items() if isinstance(hosts, dict) else ():
            for row in rows if isinstance(rows, list) else ():
                at = parse_sampled_at(row.get("sampled_at")) if isinstance(row, dict) else None
                if at is None:
                    continue
                readings = (row.get(key) for key in ("cpu_percent", "ram_percent", "disk_percent"))
                self._append(str(host), at, _sample(at, *readings))


@lru_cache(maxsize=1)
def get_history() -> HostMetricHistory:
    """Return the process-wide history, configured from the environment on first use."""
    return HostMetricHistory(
        state_dir() / HISTORY_BASENAME,
        window_s=float(os.environ.get("RUNNER_DASHBOARD_HOST_HISTORY_WINDOW_S", DEFAULT_WINDOW_S)),
        interval_s=float(os.environ.get("RUNNER_DASHBOARD_HOST_HISTORY_INTERVAL_S", DEFAULT_INTERVAL_S)),
    )


def record_fleet_status(fleet: Mapping[str, Any]) -> None:
    """Feed one fleet-status map into the history; never raises into the request path."""
    try:
        get_history().observe(fleet, now=datetime.now(UTC))
    except (OSError, ValueError) as exc:
        logger.warning("host metric history not recorded: %s", exc)


async def poll_loop(collect: Callable[[], Awaitable[object]], *, interval_s: float) -> None:
    """Run ``collect`` every ``interval_s`` so history accrues while nobody is watching."""
    while True:
        await asyncio.sleep(interval_s)
        try:
            await collect()
        except Exception as exc:  # noqa: BLE001 - one failed poll must not end the history
            logger.warning("host metric history poll failed: %s", exc)
