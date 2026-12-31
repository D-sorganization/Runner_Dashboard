"""Lane-exit coalescing, atomic work leases, and OpenBot refill (#4917).

Launchers POST an idempotent exit. Fast failures back off and can quarantine a
lane or pause a provider pool. Eligible exits debounce into one signed webhook
so Dwight's OpenBot routine is woken at most once per flight. A kill switch and
shadow mode never send that webhook. Work leases use ``INSERT ... ON CONFLICT``
so a sweep and an event-driven wake cannot own the same issue or PR.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any, TypeVar

from activity_sessions import LIVE_WINDOW_SECONDS
from coordination.lease_expiry import is_expired, portable_lease_seconds
from coordination.refill_observations import RefillCensus, current_inventory
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from head_sha import FULL_SHA_CHARS, is_canonical_head_sha
from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger("dashboard.lane_exit")

_FAST_ELAPSED_S = 90.0
_LANE_WINDOW_S = 600.0
_PROVIDER_WINDOW_S = 300.0
_QUARANTINE_FASTS = 3
_PROVIDER_PAUSE_FASTS = 2
_HOUR_S = 3600.0
_DELIVERY_LIMIT = 256

# WP8 failure-bucket taxonomy (#5040), keyed by launcher exit code. The two
# named buckets carry the Dec 8 audit evidence (5 ollama-cloud sessions dead at
# the --max-wall-time kill = exit 55, 1 at the turn default = exit 53); WP2's
# launcher exit-code contract extends this mapping rather than inventing keys.
_EXIT_55 = 55
_EXIT_53 = 53
_EXIT_CODE_BUCKETS: Mapping[int, str] = {
    _EXIT_55: "wall_time_abort",
    _EXIT_53: "turn_limit_abort",
}
_CATCHALL_FAIL_BUCKET = "other_failure"
_SUCCESS_BUCKET = "success"
_FAILURE_BUCKETS: tuple[str, ...] = ("wall_time_abort", "turn_limit_abort", _CATCHALL_FAIL_BUCKET)
_MAX_FAILURE_WINDOW_HOURS = 30 * 24
_HARD_WEBHOOK_STATUSES = frozenset({400, 401, 404, 413})
_DELIVERED_STATUSES = frozenset({200, 202})

Sender = Callable[[str, dict[str, str], bytes], int]
_T = TypeVar("_T")
_MAX_SQLITE_INTEGER = 2**63 - 1
_WL_REPO = "repo COLLATE NOCASE=?"
_WL_W = f"{_WL_REPO} AND item_type=? AND item_number=?"
_WL_COLS = (
    "repo, item_type, item_number, holder, lane_id, run_id, ttl_sec, expires_at, "
    "claimed_at, started_at, epoch, state, lease_token, head_sha, closed_at, close_reason"
)
_WL_IDENTITY = "holder, lane_id, run_id, head_sha"
_WL_IDENTITY_COLS = tuple(_WL_IDENTITY.split(", "))
_WL_LOG_PREFIX_COLS = ("event", "outcome", "epoch", "prev_epoch", "reason")
_WL_RUN_ID_INDEX = len(_WL_LOG_PREFIX_COLS) + _WL_IDENTITY_COLS.index("run_id")
_WL_LOG_ROW_LEN = len(_WL_LOG_PREFIX_COLS) + len(_WL_IDENTITY_COLS)
_WL_LCOLS = f"id, event, outcome, epoch, prev_epoch, {_WL_IDENTITY}, reason, at"
_WorkLeaseDecision = tuple[str, int, float, float | None, list[object]]
_WL_ACCEPTED_EVENTS = frozenset({"baseline", "minted", "renewed", "released", "abandoned"})
_WL_REJECTED_EVENTS = frozenset(
    {
        "ambiguous_repo",
        "head_mismatch",
        "held",
        "lease_expired",
        "release",
        "stale_read",
        "stale_token",
        "token_required",
    }
)
_WL_VKEYS, _WL_LKEYS = tuple(_WL_COLS.split(", ")[:12]), tuple(_WL_LCOLS.split(", "))
_WL_MIGS = (
    "started_at REAL NOT NULL DEFAULT 0|epoch INTEGER NOT NULL DEFAULT 1|"
    "state TEXT NOT NULL DEFAULT 'active' CHECK (typeof(state) = 'text' AND state IN ('active', 'released'))|"
    "lease_token TEXT NOT NULL DEFAULT ''|head_sha TEXT|closed_at REAL|close_reason TEXT"
).split("|")


class ContractError(ValueError):
    """A caller broke an input or state precondition."""


class LeaseConflictError(RuntimeError):
    """The stored work lease conflicts with the requested operation."""


def _valid_work_lease_state(value: object) -> bool:
    return type(value) is str and value in ("active", "released")


def _validate_work_lease_state(value: object) -> None:
    """Only an explicit release or expiry of an active row permits a successor."""
    if not _valid_work_lease_state(value):
        raise LeaseConflictError("invalid stored work lease state")


def _work_lease_time(value: object, field: str) -> float:
    """Reject timestamps that cannot be represented consistently across the fleet."""
    seconds = portable_lease_seconds(value)
    if seconds is None:
        raise LeaseConflictError(f"invalid work lease {field}")
    return seconds


def _validate_work_lease_row(row: tuple[Any, ...]) -> None:
    """Validate the stored generation even for a legacy alias without a decision log."""
    _validate_work_lease_state(row[11])
    _work_lease_epoch(row[10])
    _work_lease_time(row[7], "expires_at")
    _work_lease_time(row[8], "claimed_at")
    _work_lease_time(row[9], "started_at")


def _work_lease_epoch(value: object) -> int:
    """A persisted epoch must be a positive SQLite integer, never the absent-row sentinel."""
    if type(value) is not int or not 1 <= value <= _MAX_SQLITE_INTEGER:
        raise LeaseConflictError("invalid stored work lease epoch")
    return value


def _valid_rejected_epochs(event: str, reason: str, epoch: object, expected: object, current: int) -> bool:
    """A rejection observes the current epoch without advancing it."""
    if type(epoch) is not int:
        return False
    # A historical collision may have been reconciled since the refusal.
    if reason == "ambiguous_repo" and event in ("ambiguous_repo", "release"):
        return epoch == 0 and expected is None
    if epoch != current:
        return False
    if event == "stale_read":
        # For a stale read prev_epoch is the caller's expectation, not a predecessor.
        return type(expected) is int and 0 <= expected <= _MAX_SQLITE_INTEGER and expected != epoch
    return expected is None and (epoch > 0 or event in ("release", "stale_token"))


@dataclass(frozen=True)
class LaneExitConfig:
    """Runtime knobs. Secrets stay on this object and are never logged."""

    bearer_token: str
    webhook_url: str
    webhook_secret: str
    enabled: bool = True
    shadow_mode: bool = False
    debounce_s: float = 20.0
    wake_budget_per_hour: int = 18
    starvation_ttl_s: float = 300.0
    single_flight_ttl_s: float = 60.0


@dataclass(frozen=True)
class _Exit:
    host: str
    lane_id: str
    provider: str
    run_id: str
    exit_code: int
    elapsed_s: float
    artifact_url: str | None


@dataclass(frozen=True)
class _Pending:
    row_id: int
    run_id: str
    host: str
    lane_id: str
    provider: str
    exit_code: int
    elapsed_s: float
    artifact_url: str | None
    received_at: float


@dataclass(frozen=True)
class _Lane:
    consecutive_fast: int
    cooldown_until: float
    quarantined: bool


def _cooldown_seconds(consecutive: int) -> float:
    if consecutive <= 1:
        return 120.0
    if consecutive == 2:
        return 240.0
    if consecutive == 3:
        return 480.0
    return 1800.0


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _number_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _read_secret(value_env: str, file_env: str) -> str:
    raw = os.environ.get(value_env, "").strip()
    if raw:
        return raw
    file_name = os.environ.get(file_env, "").strip()
    if not file_name:
        return ""
    try:
        return Path(file_name).expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        log.error("lane-exit secret file unreadable env=%s", file_env)
        return ""


def default_db_path() -> Path:
    override = os.environ.get("LANE_EXIT_DB", "").strip()
    if override:
        return Path(override).expanduser()
    state = os.environ.get("DASHBOARD_STATE_DIR", "state").strip() or "state"
    return Path(state) / "lane_exit.sqlite3"


def sign_openbot(secret: str, timestamp: str, delivery_id: str, body: bytes) -> str:
    """HMAC-SHA256 of ``<timestamp>.<delivery_id>.<exact body>``."""
    signed = f"{timestamp}.{delivery_id}.".encode() + body
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _require_text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ContractError(f"{field} is required")
    return value.strip()


def _require_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(f"{field} must be an integer")
    return value


def _parse_exit(payload: Mapping[str, object]) -> _Exit:
    if "prompt" in payload:
        raise ContractError("prompt is not accepted")
    artifact = payload.get("artifact_url")
    if artifact is not None and (not isinstance(artifact, str) or len(artifact) > 2048):
        raise ContractError("artifact_url is invalid")
    elapsed = payload.get("elapsed_s")
    if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or elapsed < 0:
        raise ContractError("elapsed_s must be >= 0")
    return _Exit(
        host=_require_text(payload.get("host"), "host", 128),
        lane_id=_require_text(payload.get("lane_id"), "lane_id", 128),
        provider=_require_text(payload.get("provider"), "provider", 64),
        run_id=_require_text(payload.get("run_id"), "run_id", 128),
        exit_code=_require_int(payload.get("exit_code"), "exit_code"),
        elapsed_s=float(elapsed),
        artifact_url=artifact,
    )


def bucket_for_exit_code(exit_code: int) -> str:
    """Map a launcher exit code to its WP8 failure bucket (#5040).

    Pre: ``exit_code`` is an int launcher exit code.
    Post: 0 maps to ``success``; codes named by ``_EXIT_CODE_BUCKETS`` map to
    their bucket; any other non-zero code falls into the fail-safe catch-all,
    never silently into a success bucket.
    """
    if exit_code == 0:
        return _SUCCESS_BUCKET
    return _EXIT_CODE_BUCKETS.get(exit_code, _CATCHALL_FAIL_BUCKET)


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (float(ordered[mid - 1]) + float(ordered[mid])) / 2.0


def _result(decision: str, *, duplicate: bool = False) -> dict[str, object]:
    if decision in {"woke"}:
        wake = "sent"
    elif decision == "would_wake":
        wake = "shadow"
    elif decision in {"pending", "webhook_unavailable"}:
        wake = "pending"
    elif decision in {"fast_exit", "deduped"}:
        wake = "none"
    else:
        wake = "suppressed"
    return {"accepted": True, "duplicate": duplicate, "decision": decision, "wake": wake}


def _default_sender(url: str, headers: dict[str, str], body: bytes) -> int:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except Exception:
        log.warning("lane-exit webhook unreachable")
        return 503


class LaneExitService:
    """SQLite WAL store for exits, coalesced wakes, and work leases."""

    def __init__(
        self,
        path: Path,
        *,
        config: LaneExitConfig,
        clock: Callable[[], float] | None = None,
        sender: Sender | None = None,
    ) -> None:
        self.config = config
        self._clock = clock or time.time
        self._sender = sender or _default_sender
        self._mu = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=30.0)
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS refill_census (
              id INTEGER PRIMARY KEY CHECK (id=1), observed_at REAL NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS lane_exits (
              run_id TEXT PRIMARY KEY,
              host TEXT NOT NULL,
              lane_id TEXT NOT NULL,
              provider TEXT NOT NULL,
              exit_code INTEGER NOT NULL,
              elapsed_s REAL NOT NULL,
              artifact_url TEXT,
              received_at REAL NOT NULL,
              decision TEXT NOT NULL,
              fast INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending_wakes (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id TEXT NOT NULL,
              host TEXT NOT NULL,
              lane_id TEXT NOT NULL,
              provider TEXT NOT NULL,
              exit_code INTEGER NOT NULL,
              elapsed_s REAL NOT NULL,
              artifact_url TEXT,
              received_at REAL NOT NULL,
              state INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS lane_state (
              lane_id TEXT PRIMARY KEY,
              consecutive_fast INTEGER NOT NULL,
              cooldown_until REAL NOT NULL,
              quarantined INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS fast_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              lane_id TEXT NOT NULL,
              provider TEXT NOT NULL,
              at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS provider_pause (
              provider TEXT PRIMARY KEY,
              pause_until REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS counters (
              name TEXT PRIMARY KEY,
              value INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS idle_samples (
              kind TEXT NOT NULL,
              seconds REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS wake_log (
              at REAL NOT NULL,
              shadow INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS control (
              key TEXT PRIMARY KEY,
              value REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS work_leases (
              repo TEXT NOT NULL,
              item_type TEXT NOT NULL,
              item_number INTEGER NOT NULL,
              holder TEXT NOT NULL,
              lane_id TEXT NOT NULL,
              run_id TEXT NOT NULL,
              ttl_sec INTEGER NOT NULL,
              expires_at REAL NOT NULL,
              claimed_at REAL NOT NULL,
              PRIMARY KEY (repo, item_type, item_number)
            );
            """
        )
        self._init_work_leases()

    @classmethod
    def from_env(cls) -> LaneExitService:
        config = LaneExitConfig(
            bearer_token=_read_secret("LANE_EXIT_BEARER_TOKEN", "LANE_EXIT_BEARER_TOKEN_FILE"),
            webhook_url=os.environ.get("LANE_EXIT_WEBHOOK_URL", "").strip(),
            webhook_secret=_read_secret("LANE_EXIT_WEBHOOK_SECRET", "LANE_EXIT_WEBHOOK_SECRET_FILE"),
            enabled=_flag("LANE_EXIT_ENABLED", True),
            shadow_mode=_flag("LANE_EXIT_SHADOW_MODE", False),
            debounce_s=_number_env("LANE_EXIT_DEBOUNCE_S", 20.0),
            wake_budget_per_hour=int(_number_env("LANE_EXIT_WAKE_BUDGET", 18)),
            starvation_ttl_s=_number_env("LANE_EXIT_STARVATION_TTL_S", 300.0),
            single_flight_ttl_s=_number_env("LANE_EXIT_SINGLE_FLIGHT_TTL_S", 60.0),
        )
        return cls(default_db_path(), config=config)

    def record_exit(self, payload: Mapping[str, object]) -> dict[str, object]:
        with self._mu:
            decision = self._record(payload)
            run_id = str(decision.pop("_run_id"))
            flush = bool(decision.pop("_flush"))
        if flush:
            self._flush()
            with self._mu:
                stored = self._decision_of(run_id)
            if stored is not None:
                decision["decision"] = stored
                decision["wake"] = _result(stored)["wake"]
        return decision

    def set_starved(self, ttl_sec: float | None = None, clear: bool = False) -> dict[str, object]:
        with self._mu:
            now = self._clock()
            if clear or ttl_sec == 0:
                self._set_control("starved_until", 0.0)
                return {"starved_until": 0.0}
            ttl = self.config.starvation_ttl_s if ttl_sec is None else float(ttl_sec)
            if ttl < 0:
                raise ContractError("ttl_sec must be >= 0")
            until = now + ttl
            self._set_control("starved_until", until)
            self._set_control("starved_since", now)
            return {"starved_until": until}

    def sweep(self, census: RefillCensus | None = None) -> dict[str, object]:
        with self._mu:
            if census is not None:
                if not 0 <= self._clock() - census.observed_at <= LIVE_WINDOW_SECONDS:
                    raise ContractError("require a fresh census")
                result = self._db.execute(
                    "INSERT INTO refill_census VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                    "observed_at=excluded.observed_at, payload=excluded.payload "
                    "WHERE excluded.observed_at > observed_at OR excluded.payload = payload",
                    (census.observed_at, census.model_dump_json()),
                )
                if not result.rowcount:
                    raise LeaseConflictError("a newer or conflicting census already exists")
            cleared = self._clear_latches()
            self._set_control("starved_until", 0.0)
        wakes = self._flush()
        with self._mu:
            inventory = current_inventory(self._db, self._clock())
        return {"wakes_sent": wakes, "quarantines_cleared": cleared, "starvation_cleared": True, **inventory}

    def metrics(self) -> dict[str, object]:
        with self._mu:
            dispatch = self._samples("dispatch")
            starved = self._samples("starved")
            claims = self._counter("claims")
            collisions = self._counter("claim_collisions")
            attempts = claims + collisions
            quarantined = self._db.execute("SELECT COUNT(*) FROM lane_state WHERE quarantined=1").fetchone()
            return {
                "dispatch_idle": {"count": len(dispatch), "median_s": _median(dispatch)},
                "starved_idle": {"count": len(starved), "median_s": _median(starved)},
                "eligible_exits": self._counter("eligible_exits"),
                "deduped_exits": self._counter("deduped_exits"),
                "wakes_sent": self._counter("wakes_sent"),
                "would_wakes": self._counter("would_wakes"),
                "breaker_trips": self._counter("breaker_trips"),
                "provider_pauses": self._counter("provider_pauses"),
                "wake_budget_drops": self._counter("wake_budget_drops"),
                "claim_collisions": collisions,
                "claims": claims,
                "quarantined_lanes": int(quarantined[0] if quarantined else 0),
                "canary": {
                    "eligible_exits": self._counter("eligible_exits"),
                    "dispatch_idle_median_s": _median(dispatch),
                    "collision_rate": (collisions / attempts) if attempts else 0.0,
                },
            }

    def failure_buckets(self, window_hours: float = 24.0) -> dict[str, object]:
        """Aggregate lane exits in the trailing window into WP8 buckets (#5040).

        Pre: 0 < window_hours <= 720, else ``ContractError``.
        Post: ``buckets`` always carries every canonical failure key (zero
        filled), bucket values sum to ``failures``, and ``by_provider`` is
        sorted by provider name.
        """
        window_hours = float(window_hours)
        if window_hours <= 0 or window_hours > _MAX_FAILURE_WINDOW_HOURS:
            raise ContractError("window_hours must be in (0, 720]")
        now = self._clock()
        with self._mu:
            rows = self._db.execute(
                "SELECT provider, exit_code FROM lane_exits WHERE received_at >= ?",
                (now - window_hours * _HOUR_S,),
            ).fetchall()
        buckets = dict.fromkeys(_FAILURE_BUCKETS, 0)
        by_provider: dict[str, dict[str, int]] = {}
        successes = 0
        for provider, exit_code in rows:
            bucket = bucket_for_exit_code(int(exit_code))
            if bucket == _SUCCESS_BUCKET:
                successes += 1
                continue
            buckets[bucket] += 1
            provider_buckets = by_provider.setdefault(provider, dict.fromkeys(_FAILURE_BUCKETS, 0))
            provider_buckets[bucket] += 1
        return {
            "window_hours": window_hours,
            "computed_at": datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total_exits": len(rows),
            "successes": successes,
            "failures": len(rows) - successes,
            "buckets": buckets,
            "by_provider": {provider: by_provider[provider] for provider in sorted(by_provider)},
        }

    def claim(self, payload: Mapping[str, object]) -> dict[str, object]:
        key = self._wl_key(payload.get("repo"), payload.get("item_type"), payload.get("item_number"))
        repo, item_type, item_number = key
        holder = _require_text(payload.get("holder"), "holder", 128)
        lane_id = _require_text(payload.get("lane_id"), "lane_id", 128)
        run_id = _require_text(payload.get("run_id"), "run_id", 128)
        ttl_sec = _require_int(payload.get("ttl_sec"), "ttl_sec")
        if ttl_sec <= 0 or ttl_sec > 86400:
            raise ContractError("ttl_sec is out of range")
        exp_ep, sha, raw_tok = payload.get("expect_epoch"), payload.get("head_sha"), payload.get("lease_token")
        if exp_ep is not None:
            exp_ep = _require_int(exp_ep, "expect_epoch")
            if not 0 <= exp_ep <= _MAX_SQLITE_INTEGER:
                raise ContractError("expect_epoch must fit a non-negative SQLite integer")
        if (item_type == "pr" or sha is not None) and not is_canonical_head_sha(
            sha, min_chars=FULL_SHA_CHARS, max_chars=FULL_SHA_CHARS
        ):
            raise ContractError("head_sha must be a 40-character lowercase hex SHA")
        tok_in = None if raw_tok is None else _require_text(raw_tok, "lease_token", 128)
        actor, lbl = (holder, lane_id, run_id), f"{repo} {item_type}#{item_number}"

        def _body() -> tuple[str, dict[str, object] | None]:
            k, row, ambiguous = self._wl_resolve(key)
            # A missing row has no accepted history. Only a new mint can reuse a run.
            used = False
            if row is not None and tok_in is None:
                used = (
                    str(row[5]) == run_id
                    or self._db.execute(
                        f"SELECT 1 FROM work_lease_log WHERE {_WL_W} AND outcome='accepted' AND run_id=? LIMIT 1",
                        (*k, run_id),
                    ).fetchone()
                    is not None
                )
            now = _work_lease_time(self._clock(), "clock")
            new_exp = now + ttl_sec
            if portable_lease_seconds(new_exp) is None or new_exp <= now:
                raise LeaseConflictError("work lease deadline must be finite and later than the clock")
            ep, st = (_work_lease_epoch(row[10]), str(row[11])) if row else (0, "free")
            h, exp = (str(row[3]), row[7]) if row else ("", 0.0)
            ctx = f"holder={h} epoch={ep} expires_at={exp}"

            def _rej(ev: str, why: str, prev: int | None = None) -> tuple[str, None]:
                self._wl_log((*k, ev, "rejected", ep, prev, *actor, sha, why, now))
                return f"{ev}: {lbl} ({ctx})", None

            if ambiguous:
                return _rej("ambiguous_repo", "ambiguous_repo")
            if exp_ep is not None and exp_ep != ep:
                return _rej("stale_read", f"expect_epoch={exp_ep}", exp_ep)
            if row is not None and st == "active" and not is_expired(exp, now=now):
                if (h, str(row[4]), str(row[5])) != actor:
                    return _rej("held", "held")
                # Legacy migration placeholders are derivable from the public lease list.
                if tok_in is not None and (tok_in != str(row[12]) or tok_in.startswith("legacy:")):
                    return _rej("stale_token", "stale_token")
                if (row[13] is not None or sha is not None) and sha != row[13]:
                    return _rej("head_mismatch", "head_mismatch")
                if tok_in is None:
                    return _rej("token_required", "token_required")
                self._db.execute(
                    f"UPDATE work_leases SET ttl_sec=?, expires_at=?, claimed_at=? WHERE {_WL_W}",
                    (ttl_sec, new_exp, now, *k),
                )
                self._wl_log(
                    (*k, "renewed", "accepted", ep, None, *actor, row[13], "renew", now), grant_expires_at=new_exp
                )
                return "", self._wl_view(
                    (*k, *actor, ttl_sec, new_exp, now, row[9], ep, "active", row[12], row[13]), tok=True
                )
            if tok_in is not None:
                is_exp = row is not None and st == "active" and tok_in == str(row[12])
                return _rej("lease_expired" if is_exp else "stale_token", "non_live_token")
            if used:
                return _rej("lease_expired", "run_id_reused")
            if ep == _MAX_SQLITE_INTEGER:
                raise LeaseConflictError("work lease epoch exhausted")
            if row is not None and st == "active":
                self._wl_log((*k, "abandoned", "accepted", ep, None, *row[3:6], row[13], "expired", now))
            new_ep, new_tok = ep + 1, f"{ep + 1}:{uuid.uuid4().hex}"
            why = "fresh" if row is None else ("reclaim_released" if st == "released" else "reclaim_expired")
            self._db.execute(
                f"INSERT INTO work_leases ({_WL_COLS}) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, NULL, NULL) "
                "ON CONFLICT(repo, item_type, item_number) DO UPDATE SET "
                "holder=excluded.holder, lane_id=excluded.lane_id, run_id=excluded.run_id, "
                "ttl_sec=excluded.ttl_sec, expires_at=excluded.expires_at, claimed_at=excluded.claimed_at, "
                "started_at=excluded.started_at, epoch=excluded.epoch, state='active', "
                "lease_token=excluded.lease_token, head_sha=excluded.head_sha, closed_at=NULL, close_reason=NULL",
                (*k, *actor, ttl_sec, new_exp, now, now, new_ep, new_tok, sha),
            )
            self._wl_log((*k, "minted", "accepted", new_ep, ep, *actor, sha, why, now), grant_expires_at=new_exp)
            return "", self._wl_view((*k, *actor, ttl_sec, new_exp, now, now, new_ep, "active", new_tok, sha), tok=True)

        with self._mu:
            err, rec = self._wl_tx(_body)
            if rec is None:
                self._bump("claim_collisions")
                raise LeaseConflictError(err)
            self._bump("claims")
            return rec

    def release(self, payload: Mapping[str, object]) -> None:
        key = self._wl_key(payload.get("repo"), payload.get("item_type"), payload.get("item_number"))
        repo, item_type, item_number = key
        holder = _require_text(payload.get("holder"), "holder", 128)
        tok = _require_text(payload.get("lease_token"), "lease_token", 128)
        lbl = f"{repo} {item_type}#{item_number}"

        def _body() -> str:
            k, row, ambiguous = self._wl_resolve(key)
            now = _work_lease_time(self._clock(), "clock")
            if ambiguous:
                self._wl_log((*k, "release", "rejected", 0, None, holder, None, None, None, "ambiguous_repo", now))
                return f"ambiguous_repo: {lbl} has multiple stored spellings"
            ep = _work_lease_epoch(row[10]) if row else 0
            # Migration placeholders preserve old rows, but were never issued to a holder.
            if row is None or str(row[11]) != "active" or str(row[12]) != tok or tok.startswith("legacy:"):
                self._wl_log((*k, "release", "rejected", ep, None, holder, None, None, None, "stale_token", now))
                return f"stale_token: {lbl} is not active for presented token"
            if str(row[3]) != holder:
                self._wl_log((*k, "release", "rejected", ep, None, holder, None, None, None, "holder_mismatch", now))
                return f"holder_mismatch: {lbl} is not held by {holder}"
            self._db.execute(
                f"UPDATE work_leases SET state='released', closed_at=?, close_reason='released' WHERE {_WL_W}",
                (now, *k),
            )
            self._wl_log((*k, "released", "accepted", ep, None, holder, row[4], row[5], row[13], "released", now))
            return ""

        with self._mu:
            if err := self._wl_tx(_body):
                raise LeaseConflictError(err)

    def list_leases(self, repo: str | None = None) -> list[dict[str, object]]:
        with self._mu:
            now = _work_lease_time(self._clock(), "clock")
            # Unknown states must surface as conflicts, even when their deadlines have passed.
            sql = f"SELECT {_WL_COLS} FROM work_leases WHERE state IS NOT 'released'" + (
                f" AND {_WL_REPO}" if repo else ""
            )
            rows = self._db.execute(sql + " ORDER BY repo, item_type, item_number", (repo,) if repo else ()).fetchall()
        leases = []
        for row in rows:
            _validate_work_lease_row(row)
            if not is_expired(row[7], now=now):
                leases.append(self._wl_view(row, tok=False))
        return leases

    def _wl_resolve(self, key: tuple[str, str, int]) -> tuple[tuple[str, str, int], tuple[Any, ...] | None, bool]:
        """Resolve the stored spelling under BEGIN IMMEDIATE before any upsert.

        The primary key is case-sensitive. Reuse an existing spelling for the
        whole epoch history, and never choose between two pre-upgrade rows.
        """
        sql = f"SELECT {_WL_COLS} FROM work_leases WHERE {_WL_W}"
        aliases: dict[str, tuple[Any, ...]] = {}
        for match in self._db.execute(sql, key):
            # A corrupt alias must abort the transaction before we log a rejection.
            _validate_work_lease_row(match)
            aliases[match[0]] = match
        if len(aliases) > 1:
            # Older case-sensitive writers could mint epoch 1 once per spelling.
            # Check every stream before logging a rejection, never pick a winner.
            rows = self._work_lease_decisions(key, by_spelling=True)
            for spelling, history in groupby(rows, key=itemgetter(0)):
                latest = self._validate_work_lease_history(history)
                # A legacy alias can predate logging. Every recorded grant still needs its own row.
                if latest is not None:
                    self._check_work_lease_history(aliases.get(spelling), latest)
            return key, None, True
        row = next(iter(aliases.values()), None)
        latest = self._validate_work_lease_history(self._work_lease_decisions(key))
        self._check_work_lease_history(row, latest)
        if row is None:
            return key, None, False
        return (row[0], key[1], key[2]), row, False

    def _work_lease_decisions(self, key: tuple[str, str, int], *, by_spelling: bool = False) -> sqlite3.Cursor:
        order = "repo COLLATE BINARY, id" if by_spelling else "id"
        return self._db.execute(
            f"SELECT repo, event, outcome, epoch, prev_epoch, reason, at, grant_expires_at, {_WL_IDENTITY} "
            "FROM work_lease_log "
            f"WHERE {_WL_W} ORDER BY {order}",
            key,
        )

    @staticmethod
    def _validate_work_lease_history(rows: Iterable[tuple[Any, ...]]) -> _WorkLeaseDecision | None:
        """Stream decisions in order, retaining only the last valid grant or closure.

        A valid rejection never changes ownership. Check event and outcome together
        so a mislabeled release cannot disappear from the writer's snapshot.
        The separate lineage audit has a reporting limit, not a lease lifetime.
        """
        latest = None
        cur_epoch, closed = 0, False
        cur_identity: list[object] | None = None
        for decision, row in enumerate(rows, start=1):
            _, event, outcome, epoch, prev_epoch, reason, at, deadline, *identity = row
            decided_at = _work_lease_time(at, "history at")
            if outcome == "rejected":
                if event not in _WL_REJECTED_EVENTS or not _valid_rejected_epochs(
                    event, reason, epoch, prev_epoch, cur_epoch
                ):
                    raise LeaseConflictError("work lease history rejection is corrupt")
                continue
            if outcome != "accepted" or event not in _WL_ACCEPTED_EVENTS:
                raise LeaseConflictError("work lease history decision is corrupt")
            ep = _work_lease_epoch(epoch)
            if event in ("baseline", "minted"):
                if type(prev_epoch) is not int or prev_epoch != ep - 1:
                    raise LeaseConflictError("work lease history mint epoch is corrupt")
                if not all(isinstance(part, str) and part.strip() for part in identity[:3]):
                    raise LeaseConflictError("work lease history mint actor is corrupt")
                if event == "baseline" and decision != 1:
                    raise LeaseConflictError("work lease history baseline is corrupt")
                if event == "minted" and (ep != cur_epoch + 1 or (latest is not None and not closed)):
                    raise LeaseConflictError("work lease history mint is corrupt")
                cur_identity, closed = identity, False
            elif prev_epoch is not None or ep != cur_epoch or identity != cur_identity or closed:
                raise LeaseConflictError("work lease history decision is corrupt")
            elif event in ("released", "abandoned"):
                closed = True
            cur_epoch = ep
            expires_at = None if deadline is None else _work_lease_time(deadline, "history deadline")
            latest = (event, ep, decided_at, expires_at, identity)
        return latest

    @staticmethod
    def _check_work_lease_history(row: tuple[Any, ...] | None, latest: _WorkLeaseDecision | None) -> None:
        """Fence writes against partial restores using accepted history in this transaction."""
        if row is None:
            # Rejections can precede the first mint.
            if latest is not None:
                raise LeaseConflictError("missing work lease for accepted history")
            return
        epoch = _work_lease_epoch(row[10])
        if latest is None:
            raise LeaseConflictError("missing accepted history for work lease")
        # Abandonment and its successor mint always commit together.
        events = ("released",) if row[11] == "released" else ("baseline", "minted", "renewed")
        event, logged_epoch, decided_at, expires_at, identity = latest
        # Mint and renewal write the same clock sample to claimed_at and the log.
        # A migration baseline records import time instead of the original claim time.
        if (
            event not in events
            or logged_epoch != epoch
            or identity != [*row[3:6], row[13]]
            or (event in ("minted", "renewed") and decided_at != row[8])
            or (expires_at is not None and expires_at != row[7])
        ):
            raise LeaseConflictError("work lease conflicts with accepted history")

    def _wl_tx(self, body: Callable[[], _T]) -> _T:
        for i in range(8):
            try:
                already_in_transaction = self._db.in_transaction
                try:
                    self._db.execute("BEGIN IMMEDIATE")
                    res = body()
                    self._db.execute("COMMIT")
                    return res
                except BaseException:
                    # Cancellation can surface as BEGIN returns with the writer lock.
                    # A refused nested BEGIN must not roll back the caller's work.
                    if not already_in_transaction and self._db.in_transaction:
                        self._db.execute("ROLLBACK")
                    raise
            except sqlite3.OperationalError as exc:
                if ("locked" not in str(exc).lower() and "busy" not in str(exc).lower()) or i == 7:
                    raise
                time.sleep(0.02 * (2**i))
        raise AssertionError("unreachable")

    def _init_work_leases(self) -> None:
        def _init() -> None:
            cols = {str(r[1]) for r in self._db.execute("PRAGMA table_info(work_leases)").fetchall()}
            for spec in _WL_MIGS:
                if spec.split(" ", 1)[0] not in cols:
                    self._db.execute(f"ALTER TABLE work_leases ADD COLUMN {spec}")
            q = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_lease_log'"
            had = self._db.execute(q).fetchone()
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS work_lease_log (id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, "
                "item_type TEXT NOT NULL, item_number INTEGER NOT NULL, event TEXT NOT NULL, outcome TEXT NOT NULL, "
                "epoch INTEGER NOT NULL, prev_epoch INTEGER, holder TEXT, lane_id TEXT, run_id TEXT, head_sha TEXT, "
                "reason TEXT, at REAL NOT NULL)"
            )
            # A restore can roll back a renewal without changing the clock reading.
            # Never infer a historical deadline from the row we need to verify.
            if not any(r[1] == "grant_expires_at" for r in self._db.execute("PRAGMA table_info(work_lease_log)")):
                self._db.execute("ALTER TABLE work_lease_log ADD COLUMN grant_expires_at REAL")
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_wl_repo ON work_leases (repo COLLATE NOCASE, item_type, item_number)"
            )
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_wl_log_repo ON work_lease_log "
                "(repo COLLATE NOCASE, item_type, item_number, id)"
            )
            # Existing state columns predate the CHECK. Validate before any token repair.
            for (state,) in self._db.execute("SELECT state FROM work_leases"):
                _validate_work_lease_state(state)
            upd = "UPDATE work_leases SET started_at=claimed_at, lease_token='legacy:'||epoch||':'||run_id"
            # A log may already exist. Check legacy rows before overwriting their start time.
            for row in self._db.execute(f"SELECT {_WL_COLS} FROM work_leases WHERE lease_token=''"):
                _validate_work_lease_row(row)
            self._db.execute(f"{upd} WHERE lease_token=''")
            if had is None:
                now = _work_lease_time(self._clock(), "clock")
                for r in self._db.execute(f"SELECT {_WL_COLS} FROM work_leases").fetchall():
                    _validate_work_lease_row(r)
                    ep = _work_lease_epoch(r[10])
                    self._wl_log((*r[:3], "baseline", "accepted", ep, ep - 1, *r[3:6], r[13], "pre_upgrade", now))

        self._wl_tx(_init)

    def _wl_log(self, values: tuple[Any, ...], *, grant_expires_at: float | None = None) -> None:
        self._db.execute(
            "INSERT INTO work_lease_log (repo, item_type, item_number, event, outcome, epoch, prev_epoch, "
            "holder, lane_id, run_id, head_sha, reason, at, grant_expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, grant_expires_at),
        )

    @staticmethod
    def _wl_key(repo: object, item_type: object, item_number: object) -> tuple[str, str, int]:
        r, t = _require_text(repo, "repo", 200), _require_text(item_type, "item_type", 16)
        n = _require_int(item_number, "item_number")
        if t not in {"issue", "pr"} or not 1 <= n <= _MAX_SQLITE_INTEGER:
            raise ContractError("invalid work-lease key")
        return r, t, n

    @staticmethod
    def _wl_view(r: tuple[Any, ...], *, tok: bool) -> dict[str, object]:
        out: dict[str, object] = dict(zip(_WL_VKEYS, r[:12], strict=True))
        out.update(started_at=float(r[9]), epoch=_work_lease_epoch(r[10]), state=str(r[11]), head_sha=r[13])
        return {**out, "lease_token": str(r[12])} if tok else out

    def work_lease_log(
        self, repo: str, item_type: str, item_number: int, *, limit: int = 200
    ) -> list[dict[str, object]]:
        k, lim = self._wl_key(repo, item_type, item_number), _require_int(limit, "limit")
        if not 1 <= lim <= 1000:
            raise ContractError("limit must be in 1..1000")
        with self._mu:
            sql = f"SELECT {_WL_LCOLS} FROM work_lease_log WHERE {_WL_W} ORDER BY id DESC LIMIT ?"
            rows = self._db.execute(sql, (*k, lim)).fetchall()
        return [dict(zip(_WL_LKEYS, r, strict=True)) for r in reversed(rows)]

    def verify_work_lease_lineage(self, repo: str, item_type: str, item_number: int) -> list[str]:
        """Check epoch order, identity and final state against the decision log in one snapshot."""
        k, cap = self._wl_key(repo, item_type, item_number), 100_000
        with self._mu, self._db:
            # Autocommit SELECTs otherwise see separate snapshots across hub processes.
            self._db.execute("BEGIN")
            sql = (
                f"SELECT {', '.join(_WL_LOG_PREFIX_COLS)}, {_WL_IDENTITY} "
                f"FROM work_lease_log WHERE {_WL_W} ORDER BY id ASC LIMIT ?"
            )
            rows = self._db.execute(sql, (*k, cap + 1)).fetchall()
            epochs = self._db.execute(
                f"SELECT epoch, state, {_WL_IDENTITY} FROM work_leases WHERE {_WL_W} LIMIT 2", k
            ).fetchall()
        if len(epochs) > 1:
            return ["ambiguous_repo"]
        live = epochs[0] if epochs else None
        bad, known, prevs, last_ep = ([f"claim log exceeded {cap}"] if len(rows) > cap else []), set(), set(), 0
        closed_by = ""
        minted_identity: tuple[object, ...] | None = None
        run_epochs: dict[str, int] = {}
        run_last_epoch: dict[str, int] = {}
        seen_reuse_pairs: set[tuple[str, int, int]] = set()
        seen_regressions: set[tuple[str, int, int]] = set()
        for decision, r in enumerate(rows[:cap], start=1):
            if len(r) != _WL_LOG_ROW_LEN:
                bad.append(f"invalid claim row at decision {decision}")
                continue
            ev, out, epoch, prev, reason = r[: len(_WL_LOG_PREFIX_COLS)]
            valid_epoch = type(epoch) is int and 1 <= epoch <= _MAX_SQLITE_INTEGER
            valid_pair = valid_epoch and type(prev) is int and prev == epoch - 1
            if ev == "baseline":
                # Only the initial migration can seed history. Never replace a trusted identity.
                if decision != 1 or out != "accepted" or not valid_pair:
                    bad.append(f"invalid baseline at decision {decision}")
                    continue
            if out != "accepted":
                if not _valid_rejected_epochs(ev, reason, epoch, prev, last_ep):
                    bad.append(f"invalid rejected epoch at decision {decision}")
                continue
            if not valid_epoch:
                bad.append(f"invalid {ev} epoch at decision {decision}")
                continue
            ep = epoch
            identity = r[len(_WL_LOG_PREFIX_COLS) :]
            if ev in {"baseline", "minted"}:
                if not valid_pair:
                    bad.append(f"invalid mint at decision {decision}")
                    continue
                # Apply the writer's length check before trimming, preserving case.
                try:
                    run_id = _require_text(r[_WL_RUN_ID_INDEX], "run_id", 128)
                except ContractError:
                    run_id = None
                if run_id is None or not all(isinstance(part, str) and part.strip() for part in identity[:2]):
                    bad.append(f"invalid {ev} actor epoch={ep}")
                if run_id is not None:
                    prior_last = run_last_epoch.get(run_id)
                    first = run_epochs.setdefault(run_id, ep)
                    if first != ep:
                        pair = (run_id, first, ep)
                        if pair not in seen_reuse_pairs:
                            seen_reuse_pairs.add(pair)
                            bad.append(f"run_id reused epoch={first} epoch={ep}")
                    if prior_last is not None and ep <= prior_last:
                        regression = (run_id, first, ep)
                        if regression not in seen_regressions:
                            seen_regressions.add(regression)
                            bad.append(f"epoch regression epoch={ep} first_epoch={first}")
                    run_last_epoch[run_id] = ep if prior_last is None else max(prior_last, ep)
                minted_identity = identity
                if ev == "baseline":
                    known.add(ep)
                    last_ep = ep
                    continue
                if ep != last_ep + 1 or prev in prevs:
                    bad.append(f"invalid mint epoch={ep} prev={prev}")
                elif last_ep and not closed_by:
                    # Expired leases also need a logged abandonment before reclaim.
                    bad.append(f"mint epoch={ep} without closure of epoch={last_ep}")
                prevs.add(prev)
                known.add(ep)
                last_ep = ep
                closed_by = ""
            elif ev in {"renewed", "released", "abandoned"}:
                if ep not in known:
                    bad.append(f"unminted {ev} epoch={ep}")
                elif ep != last_ep:
                    bad.append(f"superseded {ev} epoch={ep} current={last_ep}")
                elif closed_by:
                    bad.append(f"{ev} on closed epoch={ep} ({closed_by})")
                elif identity != minted_identity:
                    bad.append(f"{ev} identity mismatch epoch={ep}")
                elif ev in {"released", "abandoned"}:
                    closed_by = ev
        if live is None:
            if known:
                bad.append(f"missing work lease for logged epoch {last_ep}")
            return bad

        valid_state = _valid_work_lease_state(live[1])
        if type(live[0]) is not int or not 1 <= live[0] <= _MAX_SQLITE_INTEGER:
            bad.append("invalid live epoch")
            if not valid_state:
                bad.append("invalid live state")
            return bad

        # A partial log cannot predict the final state, but the stored value must still be valid.
        complete = live[0] == last_ep and len(rows) <= cap
        if live[0] != last_ep:
            bad.append(f"live epoch {live[0]} != logged {last_ep}")
        elif live[2:] != minted_identity:
            bad.append(f"work lease row identity mismatch epoch={last_ep}")
        if complete and closed_by == "abandoned":
            # Abandonment and its successor mint commit together.
            bad.append(f"abandoned epoch={last_ep} without successor")
        if not valid_state or (complete and closed_by != "abandoned" and live[1] != (closed_by or "active")):
            bad.append(f"work lease row state mismatch epoch={live[0]}")
        return bad

    def _record(self, payload: Mapping[str, object]) -> dict[str, object]:
        exit_row = _parse_exit(payload)
        existing = self._decision_of(exit_row.run_id)
        if existing is not None:
            self._bump("deduped_exits")
            result = _result(existing, duplicate=True)
            result["_run_id"] = exit_row.run_id
            result["_flush"] = False
            return result
        now = self._clock()
        if not self.config.enabled:
            decision = "kill_switch"
            self._insert_exit(exit_row, now, decision, fast=False)
            log.info("lane-exit decision=%s run_id=%s lane_id=%s", decision, exit_row.run_id, exit_row.lane_id)
            return self._tagged(exit_row.run_id, decision, flush=False)
        fast = exit_row.elapsed_s < _FAST_ELAPSED_S or exit_row.exit_code != 0
        if fast:
            decision = self._record_fast(exit_row, now)
            self._insert_exit(exit_row, now, decision, fast=True)
            log.info("lane-exit decision=%s run_id=%s lane_id=%s", decision, exit_row.run_id, exit_row.lane_id)
            return self._tagged(exit_row.run_id, decision, flush=False)
        self._bump("eligible_exits")
        suppressed = self._healthy_gate(exit_row.lane_id, exit_row.provider, now)
        if suppressed is not None:
            self._insert_exit(exit_row, now, suppressed, fast=False)
            log.info("lane-exit decision=%s run_id=%s lane_id=%s", suppressed, exit_row.run_id, exit_row.lane_id)
            return self._tagged(exit_row.run_id, suppressed, flush=False)
        self._insert_exit(exit_row, now, "pending", fast=False)
        self._db.execute(
            "INSERT INTO pending_wakes ("
            "run_id, host, lane_id, provider, exit_code, elapsed_s, artifact_url, received_at, state"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (
                exit_row.run_id,
                exit_row.host,
                exit_row.lane_id,
                exit_row.provider,
                exit_row.exit_code,
                exit_row.elapsed_s,
                exit_row.artifact_url,
                now,
            ),
        )
        if self._control("coalesce_not_before") <= 0:
            self._set_control("coalesce_not_before", now + self.config.debounce_s)
        log.info("lane-exit decision=%s run_id=%s lane_id=%s", "pending", exit_row.run_id, exit_row.lane_id)
        return self._tagged(exit_row.run_id, "pending", flush=True)

    def _tagged(self, run_id: str, decision: str, *, flush: bool) -> dict[str, object]:
        result = _result(decision)
        result["_run_id"] = run_id
        result["_flush"] = flush
        return result

    def _record_fast(self, exit_row: _Exit, now: float) -> str:
        self._db.execute(
            "INSERT INTO fast_events (lane_id, provider, at) VALUES (?, ?, ?)",
            (exit_row.lane_id, exit_row.provider, now),
        )
        lane = self._lane(exit_row.lane_id)
        consecutive = lane.consecutive_fast + 1
        quarantined = lane.quarantined
        window = self._count(
            "SELECT COUNT(*) FROM fast_events WHERE lane_id=? AND at>=?",
            (exit_row.lane_id, now - _LANE_WINDOW_S),
        )
        if window >= _QUARANTINE_FASTS and not quarantined:
            quarantined = True
            self._bump("breaker_trips")
        self._db.execute(
            "INSERT INTO lane_state (lane_id, consecutive_fast, cooldown_until, quarantined) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(lane_id) DO UPDATE SET consecutive_fast=excluded.consecutive_fast, "
            "cooldown_until=excluded.cooldown_until, quarantined=excluded.quarantined",
            (exit_row.lane_id, consecutive, now + _cooldown_seconds(consecutive), int(quarantined)),
        )
        provider_hits = self._count(
            "SELECT COUNT(*) FROM fast_events WHERE provider=? AND at>=?",
            (exit_row.provider, now - _PROVIDER_WINDOW_S),
        )
        if provider_hits >= _PROVIDER_PAUSE_FASTS:
            already = self._pause_until(exit_row.provider) > now
            self._db.execute(
                "INSERT INTO provider_pause (provider, pause_until) VALUES (?, ?) "
                "ON CONFLICT(provider) DO UPDATE SET pause_until=excluded.pause_until",
                (exit_row.provider, now + _PROVIDER_WINDOW_S),
            )
            if not already:
                self._bump("provider_pauses")
        return "fast_exit"

    def _healthy_gate(self, lane_id: str, provider: str, now: float) -> str | None:
        lane = self._lane(lane_id)
        if now < lane.cooldown_until:
            return "quarantine" if lane.quarantined else "cooldown"
        if lane.quarantined or lane.consecutive_fast:
            self._reset_lane(lane_id)
        if self._pause_until(provider) > now:
            return "provider_pause"
        starved_until = self._control("starved_until")
        if starved_until > now:
            idle = now - self._control("starved_since")
            if idle > 0:
                self._db.execute("INSERT INTO idle_samples (kind, seconds) VALUES ('starved', ?)", (idle,))
            return "starved"
        if self._wakes_in_hour(now) >= self.config.wake_budget_per_hour:
            self._bump("wake_budget_drops")
            return "budget"
        return None

    def _flush(self) -> int:
        sent = 0
        while True:
            with self._mu:
                now = self._clock()
                rows = self._open_pending()
                not_before = self._control("coalesce_not_before")
                in_flight = self._control("in_flight_until") > now
                if not rows or (not_before > now and not in_flight):
                    return sent
                if in_flight:
                    self._set_control("trailing", 1.0)
                    return sent
                keep, drop, drop_decision = self._partition(rows, now)
                for row in drop:
                    self._finish_rows([row], drop_decision)
                if drop_decision == "budget" and drop and not keep:
                    self._bump("wake_budget_drops")
                if not keep:
                    self._set_control("coalesce_not_before", 0.0)
                    return sent
                self._set_control("in_flight_until", now + self.config.single_flight_ttl_s)
                body, headers = self._webhook(keep, now)
                shadow = self.config.shadow_mode
                url = self.config.webhook_url
            if shadow:
                with self._mu:
                    self._note_would_wake(keep, self._clock())
                    trailing = self._end_flight()
                if not trailing:
                    return sent
                continue
            status = self._post(url, headers, body)
            with self._mu:
                decision = self._apply_status(keep, status, self._clock())
                trailing = self._end_flight()
            if decision == "woke":
                sent += 1
            if trailing and decision == "woke":
                continue
            return sent

    def _partition(self, rows: list[_Pending], now: float) -> tuple[list[_Pending], list[_Pending], str]:
        if not self.config.enabled:
            return [], rows, "kill_switch"
        if self._control("starved_until") > now:
            return [], rows, "starved"
        if self._wakes_in_hour(now) >= self.config.wake_budget_per_hour:
            return [], rows, "budget"
        keep = [row for row in rows if self._pause_until(row.provider) <= now]
        drop = [row for row in rows if self._pause_until(row.provider) > now]
        return keep, drop, "provider_pause"

    def _post(self, url: str, headers: dict[str, str], body: bytes) -> int:
        if not url:
            log.error("lane-exit webhook url unset")
            return 503
        try:
            return self._sender(url, headers, body)
        except Exception:
            log.warning("lane-exit webhook send failed")
            return 503

    def _webhook(self, rows: list[_Pending], now: float) -> tuple[bytes, dict[str, str]]:
        newest = max(rows, key=lambda row: row.row_id)
        data: dict[str, object] = {
            "host": newest.host,
            "lane_id": newest.lane_id,
            "provider": newest.provider,
            "run_id": newest.run_id,
            "exit_code": newest.exit_code,
            "elapsed_s": newest.elapsed_s,
            "coalesced_count": len(rows),
            **current_inventory(self._db, now),
        }
        if newest.artifact_url:
            data["artifact_url"] = newest.artifact_url
        payload = {
            "type": "lane_exit_refill",
            "occurredAt": datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data": data,
        }
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        timestamp = str(int(now))
        delivery_id = f"exit{uuid.uuid4().hex}"
        if len(delivery_id) > _DELIVERY_LIMIT:
            delivery_id = delivery_id[:_DELIVERY_LIMIT]
        headers = {
            "Content-Type": "application/json",
            "x-openbot-timestamp": timestamp,
            "x-openbot-delivery-id": delivery_id,
            "x-openbot-signature": sign_openbot(self.config.webhook_secret, timestamp, delivery_id, body),
        }
        return body, headers

    def _note_would_wake(self, rows: list[_Pending], now: float) -> None:
        self._finish_rows(rows, "would_wake")
        self._bump("would_wakes")
        self._record_dispatch_idle(rows, now)
        self._set_control("coalesce_not_before", 0.0)
        run_id = rows[-1].run_id if rows else ""
        log.info("lane-exit would-wake run_id=%s", run_id)

    def _apply_status(self, rows: list[_Pending], status: int, now: float) -> str:
        if status in _DELIVERED_STATUSES:
            self._finish_rows(rows, "woke")
            self._bump("wakes_sent")
            self._db.execute("INSERT INTO wake_log (at, shadow) VALUES (?, 0)", (now,))
            self._record_dispatch_idle(rows, now)
            self._set_control("coalesce_not_before", 0.0)
            log.info("lane-exit webhook delivered status=%s", status)
            return "woke"
        if status in _HARD_WEBHOOK_STATUSES:
            self._finish_rows(rows, "webhook_rejected")
            self._set_control("coalesce_not_before", 0.0)
            log.error("lane-exit webhook rejected status=%s", status)
            return "webhook_rejected"
        log.warning("lane-exit webhook unavailable status=%s", status)
        self._mark_decision(rows, "webhook_unavailable")
        return "webhook_unavailable"

    def _end_flight(self) -> bool:
        trailing = self._control("trailing") >= 1
        self._set_control("trailing", 0.0)
        self._set_control("in_flight_until", 0.0)
        return trailing

    def _finish_rows(self, rows: list[_Pending], decision: str) -> None:
        for row in rows:
            self._db.execute("UPDATE pending_wakes SET state=1 WHERE id=?", (row.row_id,))
            self._db.execute("UPDATE lane_exits SET decision=? WHERE run_id=?", (decision, row.run_id))

    def _mark_decision(self, rows: list[_Pending], decision: str) -> None:
        for row in rows:
            self._db.execute("UPDATE lane_exits SET decision=? WHERE run_id=?", (decision, row.run_id))

    def _record_dispatch_idle(self, rows: list[_Pending], now: float) -> None:
        if not rows:
            return
        idle = now - min(row.received_at for row in rows)
        self._db.execute("INSERT INTO idle_samples (kind, seconds) VALUES ('dispatch', ?)", (idle,))

    def _open_pending(self) -> list[_Pending]:
        rows = self._db.execute(
            "SELECT id, run_id, host, lane_id, provider, exit_code, elapsed_s, artifact_url, received_at "
            "FROM pending_wakes WHERE state=0 ORDER BY id"
        ).fetchall()
        return [_Pending(*row) for row in rows]

    def _insert_exit(self, exit_row: _Exit, now: float, decision: str, *, fast: bool) -> None:
        self._db.execute(
            "INSERT INTO lane_exits ("
            "run_id, host, lane_id, provider, exit_code, elapsed_s, artifact_url, received_at, decision, fast"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                exit_row.run_id,
                exit_row.host,
                exit_row.lane_id,
                exit_row.provider,
                exit_row.exit_code,
                exit_row.elapsed_s,
                exit_row.artifact_url,
                now,
                decision,
                int(fast),
            ),
        )

    def _decision_of(self, run_id: str) -> str | None:
        row = self._db.execute("SELECT decision FROM lane_exits WHERE run_id=?", (run_id,)).fetchone()
        return str(row[0]) if row else None

    def _lane(self, lane_id: str) -> _Lane:
        row = self._db.execute(
            "SELECT consecutive_fast, cooldown_until, quarantined FROM lane_state WHERE lane_id=?",
            (lane_id,),
        ).fetchone()
        if row is None:
            return _Lane(0, 0.0, False)
        return _Lane(int(row[0]), float(row[1]), bool(row[2]))

    def _reset_lane(self, lane_id: str) -> None:
        self._db.execute("DELETE FROM fast_events WHERE lane_id=?", (lane_id,))
        self._db.execute(
            "INSERT INTO lane_state (lane_id, consecutive_fast, cooldown_until, quarantined) VALUES (?, 0, 0, 0) "
            "ON CONFLICT(lane_id) DO UPDATE SET consecutive_fast=0, cooldown_until=0, quarantined=0",
            (lane_id,),
        )

    def _clear_latches(self) -> int:
        count = self._count("SELECT COUNT(*) FROM lane_state WHERE quarantined=1", ())
        self._db.execute("UPDATE lane_state SET consecutive_fast=0, cooldown_until=0, quarantined=0")
        self._db.execute("DELETE FROM fast_events")
        return count

    def _pause_until(self, provider: str) -> float:
        row = self._db.execute("SELECT pause_until FROM provider_pause WHERE provider=?", (provider,)).fetchone()
        return float(row[0]) if row else 0.0

    def _wakes_in_hour(self, now: float) -> int:
        return self._count("SELECT COUNT(*) FROM wake_log WHERE shadow=0 AND at>?", (now - _HOUR_S,))

    def _count(self, sql: str, params: tuple[Any, ...]) -> int:
        row = self._db.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    def _counter(self, name: str) -> int:
        row = self._db.execute("SELECT value FROM counters WHERE name=?", (name,)).fetchone()
        return int(row[0]) if row else 0

    def _bump(self, name: str, amount: int = 1) -> None:
        self._db.execute(
            "INSERT INTO counters (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=value+?",
            (name, amount, amount),
        )

    def _samples(self, kind: str) -> list[float]:
        rows = self._db.execute("SELECT seconds FROM idle_samples WHERE kind=?", (kind,)).fetchall()
        return [float(row[0]) for row in rows]

    def _control(self, key: str) -> float:
        row = self._db.execute("SELECT value FROM control WHERE key=?", (key,)).fetchone()
        return float(row[0]) if row else 0.0

    def _set_control(self, key: str, value: float) -> None:
        self._db.execute(
            "INSERT INTO control (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


_SINGLETON: LaneExitService | None = None
_SINGLETON_LOCK = threading.Lock()


def get_service() -> LaneExitService:
    global _SINGLETON
    if _SINGLETON is None:
        with _SINGLETON_LOCK:
            if _SINGLETON is None:
                _SINGLETON = LaneExitService.from_env()
    return _SINGLETON


def _tokens_match(got: str, expected: str) -> bool:
    return hmac.compare_digest(hashlib.sha256(got.encode()).digest(), hashlib.sha256(expected.encode()).digest())


def require_lane_exit_auth(
    request: Request,
    service: LaneExitService = Depends(get_service),  # noqa: B008
) -> LaneExitService:
    expected = service.config.bearer_token
    if not expected:
        raise HTTPException(status_code=503, detail="lane-exit auth is not configured")
    header = request.headers.get("authorization", "")
    got = header[7:] if header.startswith("Bearer ") else ""
    if not got or not _tokens_match(got, expected):
        raise HTTPException(status_code=401, detail="Authentication required")
    return service


router = APIRouter(prefix="/api/coordination", tags=["lane-exit"])


class ExitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: str = Field(min_length=1, max_length=128)
    lane_id: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1, max_length=64)
    run_id: str = Field(min_length=1, max_length=128)
    exit_code: int
    elapsed_s: float = Field(ge=0)
    artifact_url: str | None = Field(default=None, max_length=2048)


class StarvedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ttl_sec: float | None = Field(default=None, ge=0, le=86400)
    clear: bool = False


class ClaimIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str = Field(min_length=1, max_length=200)
    item_type: str = Field(pattern=r"^(issue|pr)$")
    item_number: int = Field(strict=True, gt=0)
    holder: str = Field(min_length=1, max_length=128)
    lane_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    ttl_sec: int = Field(strict=True, ge=1, le=86400)
    expect_epoch: int | None = Field(default=None, strict=True, ge=0)
    head_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    lease_token: str | None = Field(default=None, min_length=1, max_length=128)


class ReleaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str = Field(min_length=1, max_length=200)
    item_type: str = Field(pattern=r"^(issue|pr)$")
    item_number: int = Field(strict=True, gt=0)
    holder: str = Field(min_length=1, max_length=128)
    lease_token: str = Field(min_length=1, max_length=128)


_LaneAuth = Depends(require_lane_exit_auth)


def _or_contract(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except ContractError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LeaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/lane-exit")
def post_lane_exit(body: ExitIn, service: LaneExitService = _LaneAuth) -> dict[str, object]:
    return _or_contract(lambda: service.record_exit(body.model_dump()))


@router.post("/lane-exit/starved")
def post_lane_exit_starved(body: StarvedIn, service: LaneExitService = _LaneAuth) -> dict[str, object]:
    return _or_contract(lambda: service.set_starved(body.ttl_sec, body.clear))


@router.post("/lane-exit/sweep")
def post_lane_exit_sweep(service: LaneExitService = _LaneAuth, census: RefillCensus | None = None) -> dict[str, object]:
    return _or_contract(lambda: service.sweep(census))


@router.get("/lane-exit/metrics")
def get_lane_exit_metrics(service: LaneExitService = _LaneAuth) -> dict[str, object]:
    return service.metrics()


@router.get("/lane-exit/failure-buckets")
def get_lane_exit_failure_buckets(
    service: LaneExitService = _LaneAuth,
    window_hours: float = Query(default=24.0, gt=0, le=_MAX_FAILURE_WINDOW_HOURS),
) -> dict[str, object]:
    return _or_contract(lambda: service.failure_buckets(window_hours))


@router.post("/leases/claim")
def post_lease_claim(body: ClaimIn, service: LaneExitService = _LaneAuth) -> dict[str, object]:
    return _or_contract(lambda: service.claim(body.model_dump()))


@router.post("/leases/release", status_code=204)
def post_lease_release(body: ReleaseIn, service: LaneExitService = _LaneAuth) -> Response:
    _or_contract(lambda: service.release(body.model_dump()))
    return Response(status_code=204)


@router.get("/leases")
def get_leases(
    service: LaneExitService = _LaneAuth,
    repo: str | None = Query(default=None, min_length=1, max_length=200),
) -> dict[str, object]:
    return {"leases": _or_contract(lambda: service.list_leases(repo))}
