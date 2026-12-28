"""Evening provider OAuth probes for Barb's summary (#2170 follow-up)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from itertools import count
from threading import Lock
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from staff.cli_oauth_session import (
    expire_oauth_probe,
    oauth_expiry_epoch_for_provider,
    oauth_has_refresh_token_for_provider,
    oauth_last_refresh_epoch_for_provider,
    provider_oauth_session_alive,
)
from staff.provider_spec import SUBSCRIPTION_OAUTH_PROVIDERS

log = logging.getLogger("dashboard.staff.provider_auth_preflight")

_EVENING_TZ = ZoneInfo("America/Los_Angeles")
_EVENING_HOUR = 20
_EXPIRING_HOURS = 48.0
_KEEPALIVE_INTERVAL_SECONDS = 4 * 3600
_RECOVERY_INTERVAL_SECONDS = 5 * 60
_STALE_REFRESH_DAYS = float(os.environ.get("STAFF_PROVIDER_AUTH_STALE_DAYS", "7"))

_PROBE_PROVIDERS = tuple(sorted(SUBSCRIPTION_OAUTH_PROVIDERS))

_probe_ids = count(1)
_published_probe_id = 0
_publish_lock = Lock()
_cache: dict[str, Any] = {"checked_at": None, "providers": {}, "machine": ""}


def _skip_live_provider_auth_probe() -> bool:
    return os.environ.get("STAFF_E2E_HERMETIC", "").strip() == "1"


def provider_auth_cache_snapshot() -> dict[str, Any]:
    """Age known deadlines without probing a seat or changing a published report."""
    snapshot = dict(_cache)
    providers = dict(snapshot.get("providers") or {})
    now = time.time()
    for pid, row in providers.items():
        # _classify writes UTC ISO timestamps. A refresh token may still work,
        # so defer the live verdict to the next background check.
        if row.get("status") != "ok" or not row.get("expires_at"):
            continue
        if datetime.fromisoformat(row["expires_at"]).timestamp() <= now:
            providers[pid] = {
                **row,
                "status": "expiring",
                "hours_remaining": 0.0,
                "detail": "Cached OAuth expiry reached, awaiting provider check",
            }
    snapshot["providers"] = providers
    return snapshot


def _classify(
    provider: str,
    alive: bool,
    detail: str,
    expires_at: float | None,
    last_refresh_at: float | None,
    has_refresh_token: bool = False,
) -> dict[str, Any]:
    now = time.time()
    row: dict[str, Any] = {
        "provider": provider,
        "detail": detail,
        "has_refresh_token": has_refresh_token,
    }
    if expires_at is not None:
        row["expires_at"] = datetime.fromtimestamp(expires_at, UTC).isoformat().replace("+00:00", "Z")
        row["hours_remaining"] = round(max(0.0, (expires_at - now) / 3600.0), 2)
    if last_refresh_at is not None:
        row["last_refresh_at"] = datetime.fromtimestamp(last_refresh_at, UTC).isoformat().replace("+00:00", "Z")
        row["days_since_refresh"] = round(max(0.0, (now - last_refresh_at) / 86400.0), 2)
    if not alive:
        row["status"] = "expired"
    elif last_refresh_at is not None and (now - last_refresh_at) >= _STALE_REFRESH_DAYS * 86400:
        row["status"] = "stale"
        row["detail"] = (
            f"{detail}; subscription token not refreshed in {int((now - last_refresh_at) // 86400)} days"
            if detail
            else f"subscription token not refreshed in {int((now - last_refresh_at) // 86400)} days"
        )
    elif expires_at is not None and (
        expires_at <= now or (not has_refresh_token and expires_at <= now + _EXPIRING_HOURS * 3600)
    ):
        row["status"] = "expiring"
    else:
        row["status"] = "ok"
    return row


def probe_local_provider_auth(machine: str = "", *, recovery: dict[str, Any] | None = None) -> dict[str, Any]:
    """Probe local seats, retaining healthy rows only during an early recovery check."""
    if _skip_live_provider_auth_probe():
        return {
            "checked_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "machine": machine,
            "providers": {},
            "skipped": True,
        }
    providers: dict[str, Any] = {}
    previous = recovery["providers"] if recovery else {}
    unavailable = unhealthy_providers(recovery or provider_auth_cache_snapshot())
    for pid in _PROBE_PROVIDERS:
        if previous.get(pid, {}).get("status") == "ok":
            providers[pid] = previous[pid]
            continue
        try:
            # A dispatch just before sign-in may have cached a refusal for 60s.
            # Do not let it suppress a live check for another recovery interval.
            if pid in unavailable:
                expire_oauth_probe(pid)
            alive, detail = provider_oauth_session_alive(pid)
            expires = oauth_expiry_epoch_for_provider(pid)
            refreshed = oauth_last_refresh_epoch_for_provider(pid)
            has_refresh = oauth_has_refresh_token_for_provider(pid)
            providers[pid] = _classify(pid, alive, detail, expires, refreshed, has_refresh_token=has_refresh)
        except (OSError, ValueError, OverflowError):
            # A malformed timestamp or unreadable file must not suppress other
            # renewals. Retain an existing refusal without exposing file details.
            providers[pid] = previous.get(pid) or {
                "provider": pid,
                "status": "stale",
                "detail": "Unable to verify provider credentials",
            }
    from staff.credential_mirror_health import probe_credential_mirror_health  # noqa: PLC0415

    mirror_health = probe_credential_mirror_health()
    # The report timestamp is the last complete check, including the retained seats.
    return {
        "checked_at": recovery["checked_at"] if recovery else datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "machine": machine,
        "providers": providers,
        "credential_mirrors": mirror_health,
    }


def unhealthy_providers(snapshot: dict[str, Any]) -> frozenset[str]:
    """Provider ids whose auth preflight is not ``ok`` in a ``provider_auth_cache_snapshot()``."""
    providers = snapshot.get("providers") or {}
    return frozenset(pid for pid, row in providers.items() if isinstance(row, dict) and row.get("status") != "ok")


def run_preflight_and_cache(machine: str = "", *, recovery_only: bool = False) -> dict[str, Any]:
    """Publish only if no later-started probe has already published a report."""
    global _cache, _published_probe_id
    # A cold board read can overlap the background check. Keep I/O outside the
    # lock and order successful reports by start, not the last probe to finish.
    probe_id = next(_probe_ids)
    snapshot = provider_auth_cache_snapshot() if recovery_only else None
    if snapshot and snapshot.get("machine") == machine:
        report = probe_local_provider_auth(machine, recovery=snapshot)
    else:
        report = probe_local_provider_auth(machine)
    bad = unhealthy_providers(report)
    with _publish_lock:
        if probe_id < _published_probe_id:
            return provider_auth_cache_snapshot()
        _cache = dict(report)
        _published_probe_id = probe_id
    if bad:
        log.warning("staff provider auth preflight: %s on %s", ", ".join(sorted(bad)), report.get("machine") or "local")
    return report


def attention_items_from_provider_auth(report: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    machine = str(report.get("machine") or "local")
    for pid, row in (report.get("providers") or {}).items():
        status = row.get("status")
        if status not in ("expired", "expiring", "stale"):
            continue
        failure = {
            "expired": "auth_expired",
            "expiring": "auth_expiring",
            "stale": "auth_stale",
        }[status]
        items.append(
            {
                "id": f"provider-auth-{machine}-{pid}",
                "role": "hub",
                "provider": pid,
                "machine": machine,
                "status": "blocked" if status == "expired" else "attention",
                "failure_class": failure,
                "error": row.get("detail") or f"{pid} auth {status}",
                "remediation": row.get("remediation")
                or f"Refresh {pid} credentials on {machine} (see docs/runbooks/durable-provider-credentials.md).",
            }
        )
    return items


def aggregate_provider_auth(board: dict[str, Any]) -> dict[str, Any]:
    """Fleet-wide provider auth from per-node board payloads."""
    machines: dict[str, Any] = {}
    latest: str | None = None
    for name, node in (board.get("machines") or {}).items():
        snap = node.get("provider_auth")
        if not snap:
            continue
        machines[name] = snap
        checked = snap.get("checked_at")
        if checked and (latest is None or checked > latest):
            latest = checked
    return {"checked_at": latest, "machines": machines}


def _seconds_until_next_evening_pt() -> float:
    now = datetime.now(_EVENING_TZ)
    target = now.replace(hour=_EVENING_HOUR, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return min(float(_KEEPALIVE_INTERVAL_SECONDS), max(30.0, (target - now).total_seconds()))


async def _wait_for_next_probe(remaining: float) -> bool:
    """Return True for an early recovery check that can reuse healthy rows."""
    while remaining > _RECOVERY_INTERVAL_SECONDS:
        await asyncio.sleep(_RECOVERY_INTERVAL_SECONDS)
        # A concurrent board check can publish after we chose the healthy schedule.
        snapshot = provider_auth_cache_snapshot()
        unavailable = unhealthy_providers(snapshot)
        if unavailable:
            return len(unavailable) < len(snapshot["providers"])
        remaining -= _RECOVERY_INTERVAL_SECONDS
    await asyncio.sleep(remaining)
    return False


async def periodic_provider_auth_evening_loop(machine_loader: Any) -> None:
    """Recheck unavailable seats within five minutes, preserving the next full check."""
    await asyncio.sleep(10)
    warm = provider_auth_cache_snapshot().get("checked_at") is not None
    remaining = _seconds_until_next_evening_pt() if warm else 0.0
    while True:
        deadline = monotonic() + remaining
        recovery = remaining > 0 and await _wait_for_next_probe(remaining)
        try:
            machine = str(machine_loader() or "local")
            await asyncio.to_thread(run_preflight_and_cache, machine, recovery_only=recovery)
        except Exception as exc:  # noqa: BLE001
            log.warning("staff provider auth preflight failed: %s", exc)
            # A failed full check needs a prompt retry even if the last report was healthy.
            if not recovery:
                remaining = min(_seconds_until_next_evening_pt(), _RECOVERY_INTERVAL_SECONDS)
                continue
        # A partial probe (including a failed one) never resets the full check deadline.
        remaining = max(0.0, deadline - monotonic()) if recovery else _seconds_until_next_evening_pt()
