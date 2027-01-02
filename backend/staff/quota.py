"""Live subscription quota for staff providers (issue #1587).

Every agent CLI the staff use is billed through a flat subscription, so the
limit that actually runs out is each plan's rolling usage window, not dollars.
Two CLIs publish those windows locally at no cost:

* **Claude Code** emits a ``rate_limit_event`` in ``-p --output-format
  stream-json`` output (``rate_limit_info.unifiedWindows.<window>.utilization``,
  a 0–1 fraction) and hands ``rate_limits.<window>.used_percentage`` to its
  status-line command in interactive sessions.
* **Codex** writes ``token_count`` events with ``rate_limits.primary|secondary``
  (``used_percent``, ``window_minutes``, ``resets_at``) to its session logs
  under ``~/.codex/sessions/YYYY/MM/DD/*.jsonl``.

Gemini, Antigravity, Cursor and Grok expose no quota query, so their windows are
unknown (Grok stays Usage-Tracker-reported-only, matching Cursor and Antigravity).
This module parses those sources into :class:`QuotaSnapshot` values,
keeps the newest snapshot per plan account in a small JSON store next to the
scheduler state, and answers "how full is this provider's plan right now".
It never calls a CLI and never costs quota.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from staff.store import _config_dir

log = logging.getLogger("dashboard.staff.quota")

STATE_FILE = "staff_quota.json"
# How each provider is paid for. "subscription" plans have usage windows;
# "local" models cost nothing; "prepaid" balances are gated by the fixed-budget
# allowlist (staff.prepaid_allowlist); anything else is "unknown".
BILLING: dict[str, str] = {
    "claude": "subscription",
    "codex": "subscription",
    "antigravity": "subscription",
    "gemini": "subscription",
    "cursor-agent": "subscription",
    "grok": "subscription",
    "grok_cli": "subscription",
    "grok-cli": "subscription",
    "qwen": "subscription",
    "qwen_cli": "subscription",
    "qwen-cli": "subscription",
    "muse": "subscription",
    "muse_cli": "subscription",
    "muse-cli": "subscription",
    "ollama": "local",
    "claude-ollama": "local",
    "subq": "prepaid",
    "subq_api": "prepaid",
    "subq-api": "prepaid",
}
# Provider → the plan account whose windows gate it, for providers whose quota is
# readable. ``ollama`` runs Codex with ``--oss`` on local models, not the ChatGPT
# plan, and ``claude-ollama`` talks to Ollama, not Anthropic.
QUOTA_ACCOUNT: dict[str, str] = {"claude": "claude", "codex": "codex"}
_WINDOW_NAMES = {300: "five_hour", 10080: "seven_day"}
_CODEX_FILES_SCANNED = 5
_CODEX_TAIL_BYTES = 512 * 1024


def _utc(ts: Any) -> datetime | None:
    """Epoch seconds or ISO-8601 → aware UTC datetime; anything else → None."""
    if isinstance(ts, bool):
        return None
    if isinstance(ts, int | float):
        return datetime.fromtimestamp(float(ts), UTC)
    if isinstance(ts, str) and ts.strip():
        try:
            parsed = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _iso(when: datetime | None) -> str | None:
    return when.astimezone(UTC).isoformat().replace("+00:00", "Z") if when else None


def _percent(value: Any, *, fraction: bool) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    pct = float(value) * 100.0 if fraction else float(value)
    return max(0.0, min(100.0, pct))


@dataclass(frozen=True)
class QuotaWindow:
    """One rolling usage window of a plan (e.g. ``five_hour`` at 23 %)."""

    name: str
    used_percent: float
    resets_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "used_percent": round(self.used_percent, 1), "resets_at": _iso(self.resets_at)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QuotaWindow:
        return cls(str(data["name"]), float(data["used_percent"]), _utc(data.get("resets_at")))


@dataclass(frozen=True)
class QuotaSnapshot:
    """What one source said about one plan account at one moment."""

    account: str
    observed_at: datetime
    source: str
    windows: tuple[QuotaWindow, ...]
    plan: str | None = None
    # Set while the provider reports it is refusing requests (hard limit hit).
    limited_until: datetime | None = None

    def current(self, now: datetime) -> QuotaSnapshot:
        """The snapshot as of ``now``: windows past their reset time are dropped.

        Post: every remaining window resets after ``now`` (or has no known
        reset); ``limited_until`` is cleared once it has passed. Blocking windows
        (at or above :data:`DEFAULT_CEILING_PERCENT`) also drop when the snapshot
        is older than :data:`STALE_SNAPSHOT` so a probe dispatch can refresh quota.
        """
        stale = now - self.observed_at > STALE_SNAPSHOT

        def _keep(window: QuotaWindow) -> bool:
            if window.resets_at is not None and window.resets_at <= now:
                return False
            if window.used_percent >= DEFAULT_CEILING_PERCENT and stale:
                return False
            return True

        windows = tuple(w for w in self.windows if _keep(w))
        limited = self.limited_until if self.limited_until and self.limited_until > now else None
        return replace(self, windows=windows, limited_until=limited)

    def peak(self) -> QuotaWindow | None:
        """The fullest window, or None when no window is known."""
        if not self.windows:
            return None
        return max(self.windows, key=lambda w: w.used_percent)

    def to_dict(self) -> dict[str, Any]:
        peak = self.peak()
        return {
            "account": self.account,
            "observed_at": _iso(self.observed_at),
            "source": self.source,
            "plan": self.plan,
            "limited_until": _iso(self.limited_until),
            "peak_percent": round(peak.used_percent, 1) if peak else None,
            "windows": [w.to_dict() for w in self.windows],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QuotaSnapshot:
        observed = _utc(data.get("observed_at"))
        if observed is None:
            raise ValueError("snapshot without observed_at")
        return cls(
            account=str(data["account"]),
            observed_at=observed,
            source=str(data.get("source") or ""),
            windows=tuple(QuotaWindow.from_dict(w) for w in data.get("windows") or ()),
            plan=data.get("plan"),
            limited_until=_utc(data.get("limited_until")),
        )


# ── parsers ──────────────────────────────────────────────────────────────
def from_claude_event(raw: Mapping[str, Any], *, observed_at: datetime) -> QuotaSnapshot | None:
    """Parse a Claude Code stream-json ``rate_limit_event``; None for any other event."""
    if raw.get("type") != "rate_limit_event":
        return None
    info = raw.get("rate_limit_info")
    if not isinstance(info, Mapping):
        return None
    windows: list[QuotaWindow] = []
    unified = info.get("unifiedWindows")
    if isinstance(unified, Mapping):
        for name, window in unified.items():
            if isinstance(window, Mapping):
                pct = _percent(window.get("utilization"), fraction=True)
                if pct is not None:
                    windows.append(QuotaWindow(str(name), pct, _utc(window.get("resetsAt"))))
    if not windows:
        pct = _percent(info.get("utilization"), fraction=True)
        if pct is not None and info.get("rateLimitType"):
            windows.append(QuotaWindow(str(info["rateLimitType"]), pct, _utc(info.get("resetsAt"))))
    if not windows:
        return None
    limited = _utc(info.get("resetsAt")) if info.get("status") == "rejected" else None
    return QuotaSnapshot("claude", observed_at, "claude-stream", tuple(windows), limited_until=limited)


def from_claude_statusline(payload: Mapping[str, Any], *, observed_at: datetime) -> QuotaSnapshot | None:
    """Parse the ``rate_limits`` block Claude Code hands its status-line command."""
    limits = payload.get("rate_limits")
    if not isinstance(limits, Mapping):
        return None
    windows = [
        QuotaWindow(str(name), pct, _utc(window.get("resets_at")))
        for name, window in limits.items()
        if isinstance(window, Mapping) and (pct := _percent(window.get("used_percentage"), fraction=False)) is not None
    ]
    if not windows:
        return None
    return QuotaSnapshot("claude", observed_at, "claude-statusline", tuple(windows))


def from_codex_line(obj: Mapping[str, Any]) -> QuotaSnapshot | None:
    """Parse one Codex session-log line; None unless it carries ``rate_limits``."""
    payload = obj.get("payload")
    if not isinstance(payload, Mapping):
        return None
    limits = payload.get("rate_limits")
    observed = _utc(obj.get("timestamp"))
    if not isinstance(limits, Mapping) or observed is None:
        return None
    windows: dict[str, QuotaWindow] = {}
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if not isinstance(window, Mapping):
            continue
        pct = _percent(window.get("used_percent"), fraction=False)
        if pct is None:
            continue
        minutes = window.get("window_minutes")
        name = _WINDOW_NAMES.get(minutes, f"{minutes}_minute") if isinstance(minutes, int) else slot
        windows[slot] = QuotaWindow(name, pct, _utc(window.get("resets_at")))
    if not windows:
        return None
    reached = limits.get("rate_limit_reached_type")
    limited = None
    if reached:
        hit = windows.get(str(reached)) or max(windows.values(), key=lambda w: w.used_percent)
        limited = hit.resets_at
    plan = limits.get("plan_type")
    return QuotaSnapshot(
        "codex",
        observed,
        "codex-session-log",
        tuple(windows.values()),
        plan=str(plan) if plan else None,
        limited_until=limited,
    )


# ── codex session logs ───────────────────────────────────────────────────
def codex_session_dirs() -> list[Path]:
    """Session-log roots: ``STAFF_CODEX_SESSION_DIRS`` (os.pathsep list), else ``$CODEX_HOME/sessions``."""
    configured = os.environ.get("STAFF_CODEX_SESSION_DIRS", "").strip()
    if configured:
        return [Path(part).expanduser() for part in configured.split(os.pathsep) if part.strip()]
    home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()
    return [home / "sessions"]


def _newest_session_files(dirs: Iterable[Path], limit: int) -> list[Path]:
    files: list[tuple[float, Path]] = []
    for root in dirs:
        if not root.is_dir():
            continue
        try:
            for path in root.glob("*/*/*/*.jsonl"):
                try:
                    files.append((path.stat().st_mtime, path))
                except OSError:
                    continue
        except OSError:
            continue
    files.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in files[:limit]]


def _tail_text(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _CODEX_TAIL_BYTES))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def _snapshots_in(path: Path) -> list[QuotaSnapshot]:
    """Every Codex quota reading in a session log's tail, oldest first."""
    tail = _tail_text(path)
    if tail is None:
        return []
    found: list[QuotaSnapshot] = []
    for line in tail.splitlines():
        if '"rate_limits"' not in line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, Mapping) and (snap := from_codex_line(obj)) is not None:
            found.append(snap)
    found.sort(key=lambda s: s.observed_at)
    return found


def _last_snapshot_in(path: Path) -> QuotaSnapshot | None:
    snaps = _snapshots_in(path)
    return snaps[-1] if snaps else None


def read_codex_sessions(dirs: Sequence[Path] | None = None) -> QuotaSnapshot | None:
    """Newest Codex quota snapshot found in the most recent session logs, or None."""
    found = [
        snap
        for path in _newest_session_files(dirs if dirs is not None else codex_session_dirs(), _CODEX_FILES_SCANNED)
        if (snap := _last_snapshot_in(path)) is not None
    ]
    if not found:
        return None
    return max(found, key=lambda s: s.observed_at)


def snapshots_from_codex_sessions(dirs: Sequence[Path] | None = None) -> list[QuotaSnapshot]:
    """Every Codex quota reading in the most recent session logs, oldest first (#5679).

    Session logs carry a ``rate_limits`` reading per token-count event, so the
    history needed for a first-to-last quota drop exists on disk even though
    :class:`QuotaStore` keeps only the newest snapshot per account.
    """
    snaps: list[QuotaSnapshot] = []
    for path in _newest_session_files(dirs if dirs is not None else codex_session_dirs(), _CODEX_FILES_SCANNED):
        snaps.extend(_snapshots_in(path))
    snaps.sort(key=lambda s: s.observed_at)
    return snaps


def history_snapshots(store: QuotaStore | None = None, codex_dirs: Sequence[Path] | None = None) -> list[QuotaSnapshot]:
    """All quota readings available on this node: Codex log history + newest per account.

    Post: de-duplicated by (account, observed_at), oldest first. Providers other
    than Claude/Codex have no on-node quota source, so they contribute nothing.
    """
    snaps = snapshots_from_codex_sessions(codex_dirs)
    seen = {(s.account, s.observed_at) for s in snaps}
    active_store = store or _STORE
    for snap in active_store.history():
        if (snap.account, snap.observed_at) not in seen:
            snaps.append(snap)
    snaps.sort(key=lambda s: s.observed_at)
    return snaps


# ── store ────────────────────────────────────────────────────────────────
def state_path() -> Path:
    return Path(os.environ.get("STAFF_QUOTA_STATE", str(_config_dir() / STATE_FILE))).expanduser()


class QuotaStore:
    """Newest snapshot per plan account, persisted as JSON (atomic replace)."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path or state_path()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("staff quota: state file %s unreadable (%s); starting fresh", self.path, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, account: str) -> QuotaSnapshot | None:
        with self._lock:
            raw = self._load().get(account)
        if not isinstance(raw, Mapping):
            return None
        try:
            return QuotaSnapshot.from_dict(raw)
        except (KeyError, TypeError, ValueError):
            return None

    def history(self, account: str | None = None) -> list[QuotaSnapshot]:
        """Every kept snapshot (newest-per-account plus its history), oldest first (#5679)."""
        with self._lock:
            data = self._load()
        raw_history = data.get("_history")
        by_account: dict[str, list[QuotaSnapshot]] = {}
        if isinstance(raw_history, Mapping):
            for acct, entries in raw_history.items():
                if not isinstance(entries, list):
                    continue
                parsed: list[QuotaSnapshot] = []
                for entry in entries:
                    if isinstance(entry, Mapping):
                        try:
                            parsed.append(QuotaSnapshot.from_dict(entry))
                        except (KeyError, TypeError, ValueError):
                            continue
                by_account[str(acct)] = parsed
        for acct, raw in data.items():
            if acct.startswith("_") or not isinstance(raw, Mapping):
                continue
            try:
                current = QuotaSnapshot.from_dict(raw)
            except (KeyError, TypeError, ValueError):
                continue
            entries = by_account.setdefault(acct, [])
            if all(s.observed_at != current.observed_at for s in entries):
                entries.append(current)
        accounts = [account] if account else sorted(by_account)
        snaps = [s for acct in accounts for s in by_account.get(acct, [])]
        snaps.sort(key=lambda s: s.observed_at)
        return snaps

    def record(self, snapshot: QuotaSnapshot) -> bool:
        """Keep ``snapshot`` unless a newer one is already stored. Returns whether it was kept.

        Kept snapshots are also appended to a bounded per-account history
        (``_history``, newest 200) so first-to-last quota drops (#5679) can be
        computed for stored-only sources such as Claude, whose newest snapshot
        alone cannot form a drop.
        """
        with self._lock:
            data = self._load()
            existing = data.get(snapshot.account)
            if isinstance(existing, Mapping):
                seen = _utc(existing.get("observed_at"))
                if seen is not None and seen >= snapshot.observed_at:
                    return False
            data[snapshot.account] = snapshot.to_dict()
            history = data.get("_history")
            if not isinstance(history, dict):
                history = {}
                data["_history"] = history
            entries = history.get(snapshot.account)
            if not isinstance(entries, list):
                entries = []
            entries = [
                e
                for e in entries
                if not (isinstance(e, Mapping) and _utc(e.get("observed_at")) == snapshot.observed_at)
            ]
            entries.append(snapshot.to_dict())
            history[snapshot.account] = entries[-200:]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)
            return True


_STORE = QuotaStore()


def default_store() -> QuotaStore:
    return _STORE


# ── per-provider view ────────────────────────────────────────────────────
def billing(provider: str) -> str:
    return BILLING.get(provider, "unknown")


DEFAULT_CEILING_PERCENT = 85.0
STALE_SNAPSHOT = timedelta(hours=2)


def ceiling_percent(role_ceiling: float | None = None) -> float:
    """The window share a run may start at (#1588).

    Post: the role's ``budget.max_window_percent`` when set, else
    ``STAFF_QUOTA_CEILING_PERCENT``, else 85; always within (0, 100].
    """
    if role_ceiling is not None and 0 < role_ceiling <= 100:
        return float(role_ceiling)
    try:
        value = float(os.environ.get("STAFF_QUOTA_CEILING_PERCENT") or DEFAULT_CEILING_PERCENT)
    except ValueError:
        value = DEFAULT_CEILING_PERCENT
    return value if 0 < value <= 100 else DEFAULT_CEILING_PERCENT


def headroom(
    provider: str,
    ceiling: float,
    now: datetime | None = None,
    *,
    store: QuotaStore | None = None,
    codex_dirs: Sequence[Path] | None = None,
) -> tuple[bool, str]:
    """(ok, reason): whether ``provider``'s plan is under ``ceiling`` percent in every window.

    Unknown quota never blocks: a provider with no readable or no recent source is ok.
    """
    snap = for_provider(provider, now or datetime.now(UTC), store=store, codex_dirs=codex_dirs)
    if snap is None:
        return True, f"{provider}: no quota data"
    if snap.limited_until is not None:
        return False, f"{provider}: plan limit reached until {_iso(snap.limited_until)}"
    peak = snap.peak()
    if peak is None:
        return True, f"{provider}: no open window"
    if peak.used_percent >= ceiling:
        return False, f"{provider}: {peak.name} window at {peak.used_percent:g}% (ceiling {ceiling:g}%)"
    return True, f"{provider}: {peak.name} window at {peak.used_percent:g}% of {ceiling:g}% ceiling"


def observe(
    provider: str,
    raw: Mapping[str, Any],
    *,
    store: QuotaStore | None = None,
    now: datetime | None = None,
) -> bool:
    """Record a quota event seen in a staff run's output. Returns whether it was stored."""
    if QUOTA_ACCOUNT.get(provider) != "claude":
        return False
    snap = from_claude_event(raw, observed_at=now or datetime.now(UTC))
    return snap is not None and (store or _STORE).record(snap)


def for_provider(
    provider: str,
    now: datetime,
    *,
    store: QuotaStore | None = None,
    codex_dirs: Sequence[Path] | None = None,
) -> QuotaSnapshot | None:
    """Newest known quota for ``provider``'s plan as of ``now``; None when unreadable or unseen."""
    account = QUOTA_ACCOUNT.get(provider)
    if account is None:
        return None
    candidates = [(store or _STORE).get(account)]
    if account == "codex":
        candidates.append(read_codex_sessions(codex_dirs))
    newest = max((c for c in candidates if c is not None), key=lambda s: s.observed_at, default=None)
    return newest.current(now) if newest else None


def report(
    providers: Iterable[str],
    now: datetime,
    *,
    store: QuotaStore | None = None,
    codex_dirs: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Body of ``GET /api/staff/quota``: billing kind and current windows per provider."""
    from staff.quota_reader import read_status as quota_read_status  # noqa: PLC0415

    rows = []
    for provider in providers:
        snap = for_provider(provider, now, store=store, codex_dirs=codex_dirs)
        rows.append(
            {
                "provider": provider,
                "billing": billing(provider),
                "readable": provider in QUOTA_ACCOUNT,
                "quota_status": quota_read_status(provider, now, store=store, codex_dirs=codex_dirs),
                "quota": snap.to_dict() if snap else None,
            }
        )
    return {"generated_at": _iso(now), "providers": rows}
