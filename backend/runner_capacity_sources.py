"""Sibling-distro runner snapshots merged into the local runner-capacity snapshot (#5374).

A WSL host can run a second distro whose runners have their own systemd and their
own scheduler state. The dashboard can neither list that distro's units nor read
its state file, so ``runner_capacity`` under-reported the host. A timer inside the
sibling distro writes its runner state to a path both distros can see and this
module merges the configured snapshots into the local snapshot, labelled by source.

Snapshot contract (written by the host-side timer)::

    {"source": "CT-NVMe",
     "written_at": "2026-12-25T21:00:00Z",
     "runners": [{"unit": "ControlTower-nvme-1", "status": "online", "busy": false}]}

Fail-closed: a missing, unreadable, invalid, undated or stale snapshot yields a
source record with ``status == "unknown"``, ``None`` counts and no runners, so an
absent sibling pool never reads as healthy and never inflates capacity.
"""

from __future__ import annotations

import copy
import json
import math
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EXTRA_SNAPSHOT_ENV = "RUNNER_EXTRA_SNAPSHOT"
EXTRA_SNAPSHOT_MAX_AGE_ENV = "RUNNER_EXTRA_SNAPSHOT_MAX_AGE_S"
DEFAULT_EXTRA_SNAPSHOT_MAX_AGE_S = 900.0
_COUNT_FIELDS = ("installed", "online", "busy")
_ONLINE_STATUSES = frozenset({"online", "busy", "active", "running"})


def _unknown_counts() -> dict[str, int | None]:
    """Return a fresh all-``None`` count dict: unknown is not zero."""
    return {field: None for field in _COUNT_FIELDS}


def extra_snapshot_paths(raw: str | None = None) -> tuple[Path, ...]:
    """Return the configured sibling-snapshot paths.

    Preconditions: ``raw``, when supplied, is the raw ``RUNNER_EXTRA_SNAPSHOT``
    value. Postconditions: returns the expanded, non-empty paths in configuration
    order; returns ``()`` when nothing is configured.
    """
    text = os.environ.get(EXTRA_SNAPSHOT_ENV, "") if raw is None else raw
    return tuple(Path(part).expanduser() for part in (item.strip() for item in text.split(",")) if part)


def _max_age_s() -> float:
    raw = os.environ.get(EXTRA_SNAPSHOT_MAX_AGE_ENV, "").strip()
    if not raw:
        return DEFAULT_EXTRA_SNAPSHOT_MAX_AGE_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_EXTRA_SNAPSHOT_MAX_AGE_S
    if not math.isfinite(value) or value < 0:
        return DEFAULT_EXTRA_SNAPSHOT_MAX_AGE_S
    return value


def _parse_instant(raw: object) -> datetime | None:
    """Return an aware UTC instant, or ``None`` when the timestamp is unusable."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _format_instant(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _unknown(source: str, path: Path, reason: str, *, written_at: str | None = None) -> dict[str, Any]:
    return {
        "source": source,
        "path": str(path),
        "status": "unknown",
        "reason": reason,
        "written_at": written_at,
        "age_s": None,
        "stale": True,
        "runners": [],
        "counts": _unknown_counts(),
    }


def _normalise_runners(raw: object) -> list[dict[str, Any]]:
    """Return snapshot runner entries as ``{unit, status, busy}`` dicts.

    Preconditions: ``raw`` is the snapshot's ``runners`` value as parsed. Entries
    without a non-empty ``unit``/``name`` are dropped; duplicate units are kept so
    the merge, not the reader, decides which one wins.
    """
    if not isinstance(raw, list):
        return []
    runners: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        unit = str(entry.get("unit") or entry.get("name") or "").strip()
        if not unit:
            continue
        runners.append(
            {
                "unit": unit,
                "status": str(entry.get("status") or "unknown").strip().lower(),
                "busy": bool(entry.get("busy")),
            }
        )
    return runners


def _count(runners: list[dict[str, Any]]) -> dict[str, int | None]:
    return {
        "installed": len(runners),
        "online": sum(1 for runner in runners if runner["status"] in _ONLINE_STATUSES),
        "busy": sum(1 for runner in runners if runner["busy"]),
    }


def read_extra_runner_source(
    path: Path | str,
    *,
    now: datetime | None = None,
    max_age_s: float | None = None,
) -> dict[str, Any]:
    """Read one sibling-distro runner snapshot.

    Preconditions: ``now`` is timezone-aware when supplied; ``max_age_s`` is
    ``>= 0`` when supplied. Postconditions: returns a source record whose
    ``status`` is ``ok`` only when the file parses, carries an aware
    ``written_at`` and is within ``max_age_s``; every other case is ``unknown``
    with ``None`` counts and no runners.
    """
    snapshot_path = Path(path)
    label = snapshot_path.stem or str(snapshot_path)
    if max_age_s is not None and (not math.isfinite(max_age_s) or max_age_s < 0):
        raise ValueError("max_age_s must be finite and >= 0")
    try:
        payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _unknown(label, snapshot_path, "missing")
    except OSError:
        return _unknown(label, snapshot_path, "unreadable")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _unknown(label, snapshot_path, "invalid")
    if not isinstance(payload, dict):
        return _unknown(label, snapshot_path, "invalid")

    source = str(payload.get("source") or label).strip() or label
    written_raw = payload.get("written_at")
    written = _parse_instant(written_raw)
    if written is None:
        stamp = written_raw.strip() or None if isinstance(written_raw, str) else None
        return _unknown(source, snapshot_path, "no-write-time", written_at=stamp)
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    limit = _max_age_s() if max_age_s is None else float(max_age_s)
    age_s = (moment - written).total_seconds()
    if age_s > limit:
        record = _unknown(source, snapshot_path, "stale", written_at=_format_instant(written))
        record["age_s"] = age_s
        return record
    raw_runners = payload.get("runners")
    if not isinstance(raw_runners, list):
        return _unknown(source, snapshot_path, "invalid", written_at=_format_instant(written))
    runners = _normalise_runners(raw_runners)
    return {
        "source": source,
        "path": str(snapshot_path),
        "status": "ok",
        "reason": None,
        "written_at": _format_instant(written),
        "age_s": age_s,
        "stale": False,
        "runners": runners,
        "counts": _count(runners),
    }


def collect_extra_runner_sources(
    *,
    raw_paths: str | None = None,
    now: datetime | None = None,
    max_age_s: float | None = None,
) -> list[dict[str, Any]]:
    """Read every configured sibling snapshot, in configuration order."""
    return [read_extra_runner_source(path, now=now, max_age_s=max_age_s) for path in extra_snapshot_paths(raw_paths)]


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _combined_counts(snapshot: dict[str, Any], sources: list[dict[str, Any]]) -> dict[str, Any]:
    state = snapshot.get("state")
    local_state: dict[str, Any] = state if isinstance(state, dict) else {}
    local: dict[str, int | None] = {
        "installed": _as_int(snapshot.get("installed_runners")),
        "online": _as_int(local_state.get("online")),
        "busy": _as_int(local_state.get("busy")),
    }
    known = [record for record in sources if record["status"] == "ok"]
    if known and all(record["counts"][field] is not None for record in known for field in _COUNT_FIELDS):
        extra: dict[str, int | None] = {
            field: sum(int(record["counts"][field]) for record in known) for field in _COUNT_FIELDS
        }
    else:
        extra = _unknown_counts()
    total: dict[str, int | None] = {}
    for field in _COUNT_FIELDS:
        local_value = local[field]
        extra_value = extra[field]
        total[field] = local_value + extra_value if local_value is not None and extra_value is not None else None
    unknown_sources = [record["source"] for record in sources if record["status"] != "ok"]
    return {
        "local": local,
        "extra": extra,
        "total": total,
        "complete": not unknown_sources,
        "unknown_sources": unknown_sources,
    }


def attach_extra_runner_sources(
    snapshot: dict[str, Any],
    sources: list[dict[str, Any]],
    *,
    local_units: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Attach sibling sources and additive combined counts to a capacity snapshot.

    Preconditions: ``snapshot`` is a ``_build_runner_capacity_snapshot`` result;
    ``sources`` are ``read_extra_runner_source`` records; ``local_units`` are the
    unit names the local distro already counts. Postconditions: returns
    ``snapshot`` unchanged when ``sources`` is empty; otherwise a copy carrying
    ``extra_runner_sources`` (each unit counted once, local units winning) and
    ``combined_runner_counts``. ``snapshot``'s own keys are never overwritten, so
    the local distro's counts stay authoritative.
    """
    if not sources:
        return snapshot
    merged = copy.deepcopy(snapshot)
    seen = {str(unit) for unit in local_units}
    labelled: list[dict[str, Any]] = []
    for record in sources:
        kept: list[dict[str, Any]] = []
        for runner in record["runners"]:
            if runner["unit"] in seen:
                continue
            seen.add(runner["unit"])
            kept.append(runner)
        counts: dict[str, int | None] = _count(kept) if record["status"] == "ok" else _unknown_counts()
        labelled.append({**record, "runners": kept, "counts": counts})
    merged["extra_runner_sources"] = labelled
    merged["combined_runner_counts"] = _combined_counts(merged, labelled)
    return merged
