"""Per-host fleet health gauge (#4310)."""

from __future__ import annotations

import json
import math
import os
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from host_metrics import get_host_metrics_provider, normalize_host_key

HealthLevel = Literal["green", "amber", "red"]

_DEFAULT_CAPS = {"huba": 6, "nodeb": 6, "nodea": 8}
_DEFAULT_CLI_INVENTORY_STALE_S = 1800.0
_CLI_INVENTORY_FILENAME = "fleet-cli-inventory-last.json"


def _candidate_cli_inventory_paths() -> list[Path]:
    """Derive candidate CLI inventory paths from env vars and home directories."""
    candidates: list[Path] = []
    shared_dir = os.environ.get("OPENBOT_SHARED_DIR", "").strip()
    if shared_dir:
        candidates.append(Path(shared_dir) / _CLI_INVENTORY_FILENAME)
    candidates.append(Path.home() / "OpenBot" / "Shared" / _CLI_INVENTORY_FILENAME)
    userprofile = os.environ.get("USERPROFILE", "").strip()
    if userprofile:
        candidates.append(Path(userprofile) / "OpenBot" / "Shared" / _CLI_INVENTORY_FILENAME)
    wsl_users = Path("/mnt/c/Users")
    if wsl_users.is_dir():
        try:
            for entry in sorted(wsl_users.iterdir()):
                if entry.is_dir():
                    candidates.append(entry / "OpenBot" / "Shared" / _CLI_INVENTORY_FILENAME)
        except OSError:
            pass
    return candidates


def _resolve_cli_inventory_path() -> Path | None:
    override = os.environ.get("FLEET_CLI_INVENTORY_SNAPSHOT", "").strip()
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() else None
    for candidate in _candidate_cli_inventory_paths():
        if candidate.is_file():
            return candidate
    return None


def _parse_iso_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def read_cli_inventory_summary(
    *,
    snapshot_path: Path | None = None,
    stale_after_s: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read non-PII per-host CLI session counts and freshness from fleet-cli-inventory-last.json."""
    path = snapshot_path if snapshot_path is not None else _resolve_cli_inventory_path()
    if path is None or not path.is_file():
        return {
            "available": False,
            "complete": False,
            "stale": True,
            "checked_at": None,
            "age_seconds": None,
            "by_host": {},
            "host_caps": {},
            "reason": "snapshot_missing",
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {
            "available": False,
            "complete": False,
            "stale": True,
            "checked_at": None,
            "age_seconds": None,
            "by_host": {},
            "host_caps": {},
            "reason": "snapshot_unreadable",
        }
    if not isinstance(payload, dict):
        return {
            "available": False,
            "complete": False,
            "stale": True,
            "checked_at": None,
            "age_seconds": None,
            "by_host": {},
            "host_caps": {},
            "reason": "snapshot_invalid",
        }
    checked_at_raw = payload.get("checked_at")
    checked_dt = _parse_iso_utc(checked_at_raw)
    ref_now = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    age_seconds = max(0, round((ref_now - checked_dt).total_seconds())) if checked_dt is not None else None
    max_age = (
        stale_after_s
        if stale_after_s is not None
        else float(os.environ.get("FLEET_CLI_INVENTORY_STALE_S", str(_DEFAULT_CLI_INVENTORY_STALE_S)))
    )
    complete = payload.get("complete") is True
    stale = age_seconds is None or age_seconds > max_age
    raw_by_host_val = payload.get("by_host")
    raw_by_host: dict[str, Any] = raw_by_host_val if isinstance(raw_by_host_val, dict) else {}
    by_host = {
        str(k): int(v) for k, v in raw_by_host.items() if isinstance(v, (int, float)) and not isinstance(v, bool)
    }
    raw_caps_val = payload.get("host_caps")
    raw_caps: dict[str, Any] = raw_caps_val if isinstance(raw_caps_val, dict) else {}
    host_caps = {str(k): int(v) for k, v in raw_caps.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    reason = None
    if not complete:
        reason = "snapshot_incomplete"
    elif stale:
        reason = "snapshot_stale"
    return {
        "available": True,
        "complete": complete,
        "stale": stale,
        "checked_at": checked_at_raw if isinstance(checked_at_raw, str) else None,
        "age_seconds": age_seconds,
        "by_host": by_host,
        "host_caps": host_caps,
        "reason": reason,
    }


def _default_cap(host: str) -> int:
    token = normalize_host_key(host)
    return _DEFAULT_CAPS.get(token, 16)


def _metric_percent(system: dict[str, Any], key: str, nested: str | None = None) -> float | None:
    block = system.get(key) if nested is None else (system.get(key) or {}).get(nested)
    if not isinstance(block, dict):
        return None
    return _valid_percent(block.get("percent"))


def _valid_percent(raw: object) -> float | None:
    """Return ``raw`` as a float in [0, 100]; bools, NaN, inf and out-of-range read as unknown."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if math.isnan(value) or not 0.0 <= value <= 100.0:
        return None
    return value


def _parse_hhmm(value: str) -> time:
    hour, minute = value.split(":", 1)
    return time(int(hour), int(minute))


def _schedule_entry_active(entry: dict[str, Any], now: datetime) -> bool:
    """Match runner-scheduler overnight semantics (start-day keyed past midnight)."""
    days = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    start = _parse_hhmm(str(entry.get("start") or "00:00"))
    end = _parse_hhmm(str(entry.get("end") or "23:59"))
    entry_days = set(entry.get("days") or [])
    today = days[now.weekday()]
    yesterday = days[(now.weekday() - 1) % 7]
    current = now.time().replace(second=0, microsecond=0)
    if start <= end:
        return today in entry_days and start <= current < end
    return (today in entry_days and current >= start) or (yesterday in entry_days and current < end)


def _active_schedule_window(capacity: dict[str, Any], *, at: datetime | None = None) -> dict[str, Any] | None:
    schedule = capacity.get("schedule") if isinstance(capacity, dict) else None
    state = capacity.get("state") if isinstance(capacity, dict) else None
    reason = (state or {}).get("reason") if isinstance(state, dict) else None
    if not isinstance(schedule, dict):
        return None
    tz_name = str(schedule.get("timezone") or "America/Los_Angeles")
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = ZoneInfo("UTC")
    now = at.astimezone(tz) if at is not None else datetime.now(tz)
    active: dict[str, Any] | None = None
    for entry in schedule.get("schedules") or []:
        if not isinstance(entry, dict):
            continue
        if _schedule_entry_active(entry, now):
            active = entry
            break
    if not active and reason and not str(reason).startswith("manual-target"):
        return {"name": reason, "start": "-", "end": "-", "runners": (state or {}).get("desired")}
    if not active:
        return {"name": "default", "runners": schedule.get("default_count")}
    return {
        "name": active.get("name"),
        "start": active.get("start"),
        "end": active.get("end"),
        "runners": active.get("runners"),
    }


def _windows_host_snapshot(system: dict[str, Any]) -> tuple[float | None, float | None]:
    """CPU/RAM that ``system`` already published from the Windows host cache (#5166).

    ``get_system_metrics_snapshot`` memoises the Windows cache read for up to 60 s, so
    ``memory.source == "windows-host"`` can carry a real figure while a second cache read
    in the gauge sees a failed or just-stale sample. Only Windows-sourced fields count;
    WSL VM memory and an unlabelled CPU percent are never used (#5164).
    """
    mem_block = system.get("memory")
    cpu_block = system.get("cpu")
    mem = None
    cpu = None
    if isinstance(mem_block, dict) and mem_block.get("source") == "windows-host":
        mem = _valid_percent(mem_block.get("percent"))
    if isinstance(cpu_block, dict) and cpu_block.get("host_source") == "windows-host":
        cpu = _valid_percent(cpu_block.get("percent"))
    return cpu, mem


def _is_native_linux_system(system: dict[str, Any]) -> bool:
    """Return True when ``system`` reports native Linux host metrics (not WSL2)."""
    mem = system.get("memory")
    return isinstance(mem, dict) and mem.get("source") == "linux"


def _pick_level(cpu: float | None, mem: float | None, busy: int, online: int, desired: int) -> HealthLevel:
    cpu_v = cpu if cpu is not None else 0.0
    mem_v = mem if mem is not None else 0.0
    if cpu_v >= 90 or mem_v >= 92 or (desired > 0 and online >= desired and busy >= online):
        return "red"
    if cpu is None and mem is None:
        return "amber"
    if cpu_v >= 75 or mem_v >= 85 or (busy > 0 and online > 0 and busy / max(online, 1) >= 0.8):
        return "amber"
    return "green"


def _suggested_action(level: HealthLevel, desired: int, cap: int, until_hint: str | None) -> str | None:
    if level == "green":
        return None
    target = max(2, min(cap, desired - 1))
    until = until_hint or "18:00"
    return f"lower target to {target} until {until}"


def build_host_health_gauge(host: str, system: dict[str, Any]) -> dict[str, Any]:
    raw_capacity = system.get("runner_capacity") if isinstance(system, dict) else None
    capacity = raw_capacity if isinstance(raw_capacity, dict) else {}
    state = (capacity or {}).get("state") or {}
    desired = int(state.get("desired") or capacity.get("configured_runners") or 0)
    online = int(state.get("online") or 0)
    busy = int(state.get("busy") or 0)
    cap = int(capacity.get("max_runners") or _default_cap(host))
    override = state.get("target_override") if isinstance(state, dict) else None
    metrics = get_host_metrics_provider().read_cached(host)
    cache_untrusted = isinstance(metrics, dict) and metrics.get("source") == "cache" and metrics.get("status") != "ok"
    native_fallback = cache_untrusted and _is_native_linux_system(system)
    snapshot_cpu, snapshot_mem = (None, None)
    if cache_untrusted and not native_fallback:
        snapshot_cpu, snapshot_mem = _windows_host_snapshot(system)
    windows_fallback = snapshot_cpu is not None or snapshot_mem is not None
    if windows_fallback:
        cpu = snapshot_cpu
        mem = snapshot_mem
        metrics_source = "windows-host-snapshot"
    elif cache_untrusted and not native_fallback:
        cpu = None
        mem = None
        metrics_source = "cache"
    elif native_fallback:
        cpu = _metric_percent(system, "cpu")
        mem = _metric_percent(system, "memory")
        metrics_source = "system"
    else:
        cpu = _metric_percent(metrics or system, "cpu")
        mem = _metric_percent(metrics or system, "memory")
        if mem is None and isinstance(system.get("memory"), dict):
            mem = _metric_percent(system, "memory")
        if cpu is None and isinstance(system.get("cpu"), dict):
            cpu = _metric_percent(system, "cpu")
        metrics_source = (
            "cache"
            if isinstance(metrics, dict) and metrics.get("source") == "cache"
            else ("cache" if metrics else "system")
        )
    if cache_untrusted and not native_fallback and not windows_fallback:
        level: HealthLevel = "amber"
    else:
        level = _pick_level(cpu, mem, busy, online, desired)
        if windows_fallback and (cpu is None or mem is None) and level == "green":
            level = "amber"
    until_hint = (override or {}).get("until") if isinstance(override, dict) else None
    return {
        "level": level,
        "host": host,
        "desired": desired,
        "online": online,
        "busy": busy,
        "cap": cap,
        "cpu_percent": cpu,
        "memory_percent": mem,
        "metrics_source": metrics_source,
        "schedule_window": _active_schedule_window(capacity or {}),
        "target_override": override,
        "suggested_action": _suggested_action(level, desired, cap, until_hint),
    }
