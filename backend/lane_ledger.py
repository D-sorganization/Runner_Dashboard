"""Append-only lane ledger (#5677, part of epic #5674).

One record per session — start, end, exit code, model, effort, token usage
where the log reports it, and the result line — plus periodic provider quota
snapshots. No prompt text or private data: unknown fields (including any
prompt-bearing key) are rejected rather than persisted.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

log = logging.getLogger("dashboard.lane_ledger")

MAX_RESULT_LINE = 500
_SESSION_FIELDS = {
    "session_id",
    "provider",
    "model",
    "effort",
    "started_at",
    "ended_at",
    "exit_code",
    "result_line",
    "input_tokens",
    "output_tokens",
    "total_tokens",
}
_QUOTA_FIELDS = {"provider", "captured_at", "remaining_fraction", "window_label"}


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_aware(value: Any, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


def _require_timestamp(value: Any, name: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{name} must be an ISO timestamp") from exc
    return _require_aware(value, name)


def _require_int(value: Any, name: str, *, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if not lo <= value <= hi:
        raise ValueError(f"{name} out of range [{lo}, {hi}]")
    return value


def _optional_tokens(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError(f"{name} must be finite")
    return _require_int(value, name, lo=0, hi=2**63 - 1)


def _reject_unknown(payload: Mapping[str, Any], allowed: set[str], kind: str) -> None:
    unknown = set(payload) - allowed
    if unknown:
        joined = ", ".join(sorted(str(k) for k in unknown))
        if any(str(k).lower() in {"prompt", "prompt_text", "user_prompt"} for k in unknown):
            raise ValueError(f"{kind} must not contain prompt text (unknown fields: {joined})")
        raise ValueError(f"{kind} has unknown fields: {joined}")
    missing = allowed - set(payload) - {"input_tokens", "output_tokens", "total_tokens", "window_label"}
    if missing:
        raise ValueError(f"{kind} missing fields: {', '.join(sorted(missing))}")


@dataclass(frozen=True)
class SessionRecord:
    """One completed lane session. Token fields are ``None`` when the log reports none."""

    session_id: str
    provider: str
    model: str
    effort: str
    started_at: datetime
    ended_at: datetime
    exit_code: int
    result_line: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "session_id", _require_str(self.session_id, "session_id"))
        object.__setattr__(self, "provider", _require_str(self.provider, "provider"))
        object.__setattr__(self, "model", _require_str(self.model, "model"))
        object.__setattr__(self, "effort", _require_str(self.effort, "effort"))
        start = _require_aware(self.started_at, "started_at")
        end = _require_aware(self.ended_at, "ended_at")
        if end < start:
            raise ValueError("ended_at must not be before started_at")
        object.__setattr__(self, "started_at", start)
        object.__setattr__(self, "ended_at", end)
        object.__setattr__(self, "exit_code", _require_int(self.exit_code, "exit_code", lo=-(2**31), hi=2**32 - 1))
        result = _require_str(self.result_line, "result_line")
        if "\n" in result or "\r" in result:
            raise ValueError("result_line must be a single line")
        if len(result) > MAX_RESULT_LINE:
            raise ValueError(f"result_line exceeds {MAX_RESULT_LINE} characters")
        object.__setattr__(self, "result_line", result)
        inp = _optional_tokens(self.input_tokens, "input_tokens")
        out = _optional_tokens(self.output_tokens, "output_tokens")
        total = _optional_tokens(self.total_tokens, "total_tokens")
        if total is not None and inp is not None and out is not None and total != inp + out:
            raise ValueError("total_tokens must equal input_tokens + output_tokens")
        object.__setattr__(self, "input_tokens", inp)
        object.__setattr__(self, "output_tokens", out)
        object.__setattr__(self, "total_tokens", total)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "provider": self.provider,
            "model": self.model,
            "effort": self.effort,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat(),
            "exit_code": self.exit_code,
            "result_line": self.result_line,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SessionRecord:
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        _reject_unknown(payload, _SESSION_FIELDS, "session record")
        data = dict(payload)
        data["started_at"] = _require_timestamp(data["started_at"], "started_at")
        data["ended_at"] = _require_timestamp(data["ended_at"], "ended_at")
        return cls(**data)  # type: ignore[arg-type]


@dataclass(frozen=True)
class QuotaSnapshot:
    """One periodic provider quota reading; many per provider over time."""

    provider: str
    captured_at: datetime
    remaining_fraction: float
    window_label: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", _require_str(self.provider, "provider"))
        object.__setattr__(self, "captured_at", _require_aware(self.captured_at, "captured_at"))
        value = self.remaining_fraction
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("remaining_fraction must be a number")
        frac = float(value)
        if math.isnan(frac) or math.isinf(frac):
            raise ValueError("remaining_fraction must be finite")
        if not 0.0 <= frac <= 1.0:
            raise ValueError("remaining_fraction out of range [0.0, 1.0]")
        object.__setattr__(self, "remaining_fraction", frac)
        if self.window_label is not None:
            object.__setattr__(self, "window_label", _require_str(self.window_label, "window_label"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "captured_at": self.captured_at.isoformat(),
            "remaining_fraction": self.remaining_fraction,
            "window_label": self.window_label,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> QuotaSnapshot:
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        _reject_unknown(payload, _QUOTA_FIELDS, "quota snapshot")
        data = dict(payload)
        data["captured_at"] = _require_timestamp(data["captured_at"], "captured_at")
        return cls(**data)  # type: ignore[arg-type]


class LaneLedger:
    """Append-only JSONL ledger. No update or delete API; one session record per session_id."""

    def __init__(self, path: Path) -> None:
        if not isinstance(path, Path):
            raise TypeError("path must be a Path")
        self.path = path
        self._lock = threading.Lock()

    def append_session(self, record: SessionRecord) -> Mapping[str, Any]:
        if not isinstance(record, SessionRecord):
            raise TypeError("record must be a SessionRecord")
        with self._lock:
            if any(s.session_id == record.session_id for s in self._sessions_unlocked()):
                raise ValueError(f"duplicate session record for {record.session_id!r}")
            return self._append_unlocked({"kind": "session", **record.to_dict()})

    def append_quota(self, snapshot: QuotaSnapshot) -> Mapping[str, Any]:
        if not isinstance(snapshot, QuotaSnapshot):
            raise TypeError("snapshot must be a QuotaSnapshot")
        with self._lock:
            return self._append_unlocked({"kind": "quota_snapshot", **snapshot.to_dict()})

    def records(self) -> tuple[Mapping[str, Any], ...]:
        if not self.path.exists():
            return ()
        lines = self.path.read_text(encoding="utf-8").splitlines()
        rows: list[Mapping[str, Any]] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                log.warning("lane ledger: skipping undecodable line (truncated append?)")
                continue
            if not isinstance(parsed, dict):
                log.warning("lane ledger: skipping non-object line")
                continue
            rows.append(MappingProxyType(parsed))
        return tuple(rows)

    def sessions(self) -> tuple[SessionRecord, ...]:
        return self._sessions_unlocked()

    def quota_snapshots(self, provider: str | None = None) -> tuple[QuotaSnapshot, ...]:
        out = []
        for row in self.records():
            if row.get("kind") != "quota_snapshot":
                continue
            snap = QuotaSnapshot.from_dict({k: v for k, v in row.items() if k != "kind"})
            if provider is None or snap.provider == provider:
                out.append(snap)
        return tuple(out)

    def _sessions_unlocked(self) -> tuple[SessionRecord, ...]:
        return tuple(
            SessionRecord.from_dict({k: v for k, v in row.items() if k != "kind"})
            for row in self.records()
            if row.get("kind") == "session"
        )

    def _append_unlocked(self, row: Mapping[str, Any]) -> Mapping[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        prefix = ""
        if self.path.exists() and self.path.stat().st_size > 0:
            with open(self.path, "rb") as handle:
                handle.seek(-1, 2)
                if handle.read(1) != b"\n":
                    prefix = "\n"
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(prefix + json.dumps(dict(row), sort_keys=True) + "\n")
        log.debug("lane ledger appended kind=%s", row.get("kind"))
        return MappingProxyType(dict(row))
