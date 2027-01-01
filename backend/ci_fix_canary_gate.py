"""Kill-switched canary promotion gate for CI-fix bucketing (#5305, pilot PR 2).

Routing stays on the legacy path unless the kill-switch is ON *and* a read-only
snapshot of the PR 1 shadow store proves at least ``min_samples`` clean, fresh,
classified samples with no duplicate keys. Every dispatch re-reads config/env
(no process-lifetime cache), and every outcome appends a JSONL audit receipt.
All guards are explicit raises so behaviour is identical under ``python -O``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import secrets
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ci_fix_shadow_buckets import BUCKETS, UNCLASSIFIED, bucket_ci_failure, shadow_db_path

log = logging.getLogger("dashboard.ci_fix_canary_gate")

REQUIRED_COLUMNS = (
    "repo",
    "pr_number",
    "head_sha",
    "run_id",
    "workflow_name",
    "live_failure_type",
    "bucket",
    "fingerprint",
    "recorded_at",
)
_UNIQUE_KEY = ("repo", "pr_number", "head_sha", "run_id", "workflow_name", "fingerprint")
_MAX_CONFIG_BYTES = 65_536
_MAX_DEPTH = 16
_FUTURE_SKEW_SECONDS = 5.0
_ENV_TOKENS_ON = frozenset({"1", "true", "on", "yes"})
_ENV_TOKENS_OFF = frozenset({"0", "false", "off", "no"})
# Live classifier vocabulary (ci_fix_dispatch.classify_failure_type returns only
# infra/lint/conflict/security/spec/test) -> shadow buckets that agreeing evidence
# may carry. ``test`` is the classifier catch-all, so the detailed buckets it cannot
# distinguish (test_failure, type_check, dependency_install, timeout) all agree with
# it. ``security``/``spec`` have no bucketer bucket, so no classified bucket can
# prove agreement for them (empty set: fail closed). Any live value outside this
# mapping (unknown, logic, bucket names, ...) is likewise a disagreement.
_LIVE_COMPATIBLE_BUCKETS: dict[str, frozenset[str]] = {
    "infra": frozenset({"runner_infra"}),
    "lint": frozenset({"lint_format"}),
    "conflict": frozenset({"merge_conflict"}),
    "security": frozenset(),
    "spec": frozenset(),
    "test": frozenset({"test_failure", "type_check", "dependency_install", "timeout"}),
}


class CanaryGateError(ValueError):
    """Base contract error; ``code`` is the stable machine-readable reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class CanaryConfigError(CanaryGateError):
    """Invalid canary config: bad types, thresholds, time bounds or JSON."""


class ShadowSampleIntegrityError(CanaryGateError):
    """Shadow store missing, corrupt, duplicated or malformed."""


def _valid_int(value: Any, name: str, *, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise CanaryConfigError("BOOL_AS_INT")
    if not isinstance(value, int):
        raise CanaryConfigError(f"INVALID_{name}")
    if value < minimum or (maximum is not None and value > maximum):
        raise CanaryConfigError(f"INVALID_{name}")
    return value


def _valid_time(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CanaryConfigError("INVALID_TIME_BOUND")
    try:
        result = float(value)
    except (OverflowError, ValueError):
        raise CanaryConfigError("INVALID_TIME_BOUND") from None
    if not math.isfinite(result) or result <= 0.0:
        raise CanaryConfigError("INVALID_TIME_BOUND")
    return result


@dataclass(frozen=True, slots=True)
class CanaryConfig:
    """Kill-switch + gate thresholds. Constructing an invalid config raises."""

    enabled: bool = False
    min_samples: int = 50
    max_unclassified: int = 0
    max_disagreements: int = 0
    max_age_seconds: float = 7 * 86400.0

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise CanaryConfigError("INVALID_KILL_SWITCH_TYPE")
        object.__setattr__(
            self, "min_samples", _valid_int(self.min_samples, "MIN_SAMPLES", minimum=50, maximum=1_000_000)
        )
        object.__setattr__(self, "max_unclassified", _valid_int(self.max_unclassified, "MAX_UNCLASSIFIED", minimum=0))
        object.__setattr__(
            self, "max_disagreements", _valid_int(self.max_disagreements, "MAX_DISAGREEMENTS", minimum=0)
        )
        object.__setattr__(self, "max_age_seconds", _valid_time(self.max_age_seconds))


@dataclass(frozen=True, slots=True)
class PromotionGateResult:
    eligible: bool
    clean_samples: int = 0
    stale_samples: int = 0
    unclassified_samples: int = 0
    disagreement_samples: int = 0
    total_samples: int = 0
    duplicate_keys: int = 0
    blocking_reasons: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class CanaryRouteDecision:
    route: str
    kill_switch_on: bool = False
    gate_eligible: bool = False
    clean_samples: int = 0
    reason_code: str = ""
    bucket: str = UNCLASSIFIED
    fingerprint: str = ""
    blocking_reasons: tuple[str, ...] = field(default_factory=tuple)


def _reject_constant(name: str) -> Any:
    raise CanaryConfigError("CORRUPT_CONFIG_JSON")


def _depth_exceeded(value: Any) -> bool:
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > _MAX_DEPTH:
            return True
        if isinstance(node, dict):
            stack.extend((child, depth + 1) for child in node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend((child, depth + 1) for child in node)
    return False


def _env_enabled(env: Mapping[str, str] | None) -> bool | None:
    source = os.environ if env is None else env
    raw = source.get("CI_FIX_CANARY_ENABLED")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise CanaryConfigError("INVALID_ENV_FLAG")
    token = raw.strip().lower()
    if token in _ENV_TOKENS_ON:
        return True
    if token in _ENV_TOKENS_OFF:
        return False
    raise CanaryConfigError("INVALID_ENV_FLAG")


def _config_from_payload(payload: Mapping[str, Any]) -> CanaryConfig:
    if "enabled" in payload and type(payload["enabled"]) is not bool:
        raise CanaryConfigError("INVALID_KILL_SWITCH_TYPE")
    return CanaryConfig(
        enabled=payload.get("enabled", False),
        min_samples=payload.get("min_samples", 50),
        max_unclassified=payload.get("max_unclassified", 0),
        max_disagreements=payload.get("max_disagreements", 0),
        max_age_seconds=payload.get("max_age_seconds", 7 * 86400.0),
    )


def load_canary_config(config_path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> CanaryConfig:
    """Re-read env + JSON config fresh. Fail closed: absent => OFF defaults.

    Precedence: an explicit OFF from either source wins; ON requires at least
    one source affirmatively ON and neither source OFF.
    """
    env_on = _env_enabled(env)
    file_cfg: CanaryConfig | None = None
    file_enabled_explicit = False
    if config_path is not None:
        path = Path(config_path)
        try:
            is_file = path.is_file()
        except OSError:
            raise CanaryConfigError("CORRUPT_CONFIG_JSON") from None
        if is_file:
            try:
                size = path.stat().st_size
            except OSError:
                raise CanaryConfigError("CORRUPT_CONFIG_JSON") from None
            if size > _MAX_CONFIG_BYTES:
                raise CanaryConfigError("CORRUPT_CONFIG_JSON")
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                raise CanaryConfigError("CORRUPT_CONFIG_JSON") from None
            try:
                payload = json.loads(text, parse_constant=_reject_constant)
            except RecursionError:
                raise CanaryConfigError("CONFIG_NESTING_EXCEEDED") from None
            except (json.JSONDecodeError, ValueError):
                raise CanaryConfigError("CORRUPT_CONFIG_JSON") from None
            if not isinstance(payload, dict):
                raise CanaryConfigError("CORRUPT_CONFIG_JSON")
            if _depth_exceeded(payload):
                raise CanaryConfigError("CONFIG_NESTING_EXCEEDED")
            file_enabled_explicit = "enabled" in payload
            file_cfg = _config_from_payload(payload)
    # Only an explicit OFF vetoes; a config file without an "enabled" key is silent.
    if env_on is False or (file_enabled_explicit and file_cfg is not None and file_cfg.enabled is False):
        enabled = False
    elif env_on is True or (file_enabled_explicit and file_cfg is not None and file_cfg.enabled is True):
        enabled = True
    else:
        enabled = False
    base = file_cfg or CanaryConfig()
    return CanaryConfig(
        enabled=enabled,
        min_samples=base.min_samples,
        max_unclassified=base.max_unclassified,
        max_disagreements=base.max_disagreements,
        max_age_seconds=base.max_age_seconds,
    )


def write_canary_config_atomic(config_path: Path | str, payload: Mapping[str, Any] | CanaryConfig) -> Path:
    """Validate, then atomically replace ``config_path`` (tmp + fsync + os.replace)."""
    data = asdict(payload) if isinstance(payload, CanaryConfig) else dict(payload)
    _config_from_payload(data)  # validate before touching disk; prior config intact on failure
    try:
        text = json.dumps(data, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        raise CanaryConfigError("CORRUPT_CONFIG_JSON") from None
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise CanaryConfigError("CONFIG_WRITE_FAILED") from None
    return path


def append_audit_receipt(audit_path: Path | str | None, **receipt: Any) -> None:
    """Append one single-line JSONL receipt (fsync). No-op without a path."""
    if audit_path is None:
        return
    entry = {
        "ts_utc": receipt.get("ts_utc") or datetime.now(UTC).isoformat(),
        "event": receipt.get("event", ""),
        "route": receipt.get("route", ""),
        "kill_switch_on": bool(receipt.get("kill_switch_on", False)),
        "gate_eligible": bool(receipt.get("gate_eligible", False)),
        "clean_samples": int(receipt.get("clean_samples", 0)),
        "reason_code": receipt.get("reason_code", ""),
        "bucket": receipt.get("bucket", ""),
        "fingerprint": receipt.get("fingerprint", ""),
    }
    line = json.dumps(entry, sort_keys=True, allow_nan=False)
    path = Path(audit_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _parse_recorded_at(value: Any) -> float:
    if not isinstance(value, str) or not value.strip():
        raise ShadowSampleIntegrityError("MALFORMED_SHADOW_SAMPLE")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ShadowSampleIntegrityError("MALFORMED_SHADOW_SAMPLE") from None
    if parsed.tzinfo is None:
        raise ShadowSampleIntegrityError("MALFORMED_SHADOW_SAMPLE")
    try:
        return parsed.astimezone(UTC).timestamp()
    except (OverflowError, OSError, ValueError):
        # e.g. year 0001 with a positive offset underflows UTC conversion.
        raise ShadowSampleIntegrityError("MALFORMED_SHADOW_SAMPLE") from None


def _has_unique_constraint(conn: sqlite3.Connection) -> bool:
    for row in conn.execute("PRAGMA index_list(ci_fix_shadow_buckets)").fetchall():
        # columns: seq, name, unique, origin, partial
        if len(row) < 3 or not row[2]:
            continue
        cols = tuple(info[2] for info in conn.execute(f"PRAGMA index_info({row[1]})").fetchall())
        if cols == _UNIQUE_KEY:
            return True
    return False


def evaluate_promotion_gate(
    db_path: Path | str | None = None,
    *,
    now_ts: Any = None,
    config: CanaryConfig | None = None,
    **overrides: Any,
) -> PromotionGateResult:
    """Recompute eligibility from a read-only snapshot. Raises on corrupt/duplicate stores."""
    cfg = config or CanaryConfig()
    if overrides:
        cfg = CanaryConfig(
            enabled=overrides.pop("enabled", cfg.enabled),
            min_samples=overrides.pop("min_samples", cfg.min_samples),
            max_unclassified=overrides.pop("max_unclassified", cfg.max_unclassified),
            max_disagreements=overrides.pop("max_disagreements", cfg.max_disagreements),
            max_age_seconds=overrides.pop("max_age_seconds", cfg.max_age_seconds),
        )
        if overrides:
            raise CanaryConfigError("INVALID_CONFIG")
    # Re-validate even a forged/duplicated config object.
    _valid_int(cfg.min_samples, "MIN_SAMPLES", minimum=50, maximum=1_000_000)
    _valid_int(cfg.max_unclassified, "MAX_UNCLASSIFIED", minimum=0)
    _valid_int(cfg.max_disagreements, "MAX_DISAGREEMENTS", minimum=0)
    max_age = _valid_time(cfg.max_age_seconds)
    now = _valid_time(now_ts if now_ts is not None else datetime.now(UTC).timestamp())

    path = Path(db_path) if db_path is not None else shadow_db_path()
    try:
        is_unusable = path.is_symlink() or not path.is_file()
    except OSError:
        raise ShadowSampleIntegrityError("CORRUPT_SHADOW_DB") from None
    if is_unusable:
        raise ShadowSampleIntegrityError("CORRUPT_SHADOW_DB")
    try:
        conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        raise ShadowSampleIntegrityError("CORRUPT_SHADOW_DB") from None
    rows: list[tuple[Any, ...]]
    with closing(conn):
        try:
            found = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ci_fix_shadow_buckets'"
            ).fetchone()
            if found is None:
                raise ShadowSampleIntegrityError("MISSING_SHADOW_SCHEMA")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(ci_fix_shadow_buckets)").fetchall()}
            if not set(REQUIRED_COLUMNS).issubset(columns):
                raise ShadowSampleIntegrityError("MISSING_SHADOW_SCHEMA")
            if not _has_unique_constraint(conn):
                raise ShadowSampleIntegrityError("MISSING_UNIQUE_CONSTRAINT")
            rows = conn.execute(
                "SELECT repo, pr_number, head_sha, run_id, workflow_name, "
                "live_failure_type, bucket, fingerprint, recorded_at FROM ci_fix_shadow_buckets"
            ).fetchall()
        except ShadowSampleIntegrityError:
            raise
        except sqlite3.Error:
            raise ShadowSampleIntegrityError("CORRUPT_SHADOW_DB") from None

    seen: set[tuple[Any, ...]] = set()
    duplicate_keys = 0
    for row in rows:
        key = tuple(row[i] for i in (0, 1, 2, 3, 4, 7))
        if key in seen:
            duplicate_keys += 1
        seen.add(key)
    if duplicate_keys:
        raise ShadowSampleIntegrityError("DUPLICATE_SHADOW_SAMPLE_KEY")

    clean = stale = unclassified = disagreements = 0
    for row in rows:
        live_type, bucket, fingerprint = str(row[5] or ""), str(row[6] or ""), str(row[7] or "")
        sample_ts = _parse_recorded_at(row[8])
        age = now - sample_ts
        if age < -_FUTURE_SKEW_SECONDS:
            raise ShadowSampleIntegrityError("FUTURE_SKEWED_SHADOW_SAMPLE")
        if age > max_age:
            stale += 1
            continue
        if bucket not in BUCKETS or bucket == UNCLASSIFIED or not fingerprint.strip():
            unclassified += 1
            continue
        compatible = _LIVE_COMPATIBLE_BUCKETS.get(live_type.strip().lower())
        if compatible is None or bucket not in compatible:
            disagreements += 1
            continue
        clean += 1

    reasons: list[str] = []
    if unclassified > cfg.max_unclassified:
        reasons.append("UNCLASSIFIED_THRESHOLD_EXCEEDED")
    if disagreements > cfg.max_disagreements:
        reasons.append("DISAGREEMENT_THRESHOLD_EXCEEDED")
    if clean < cfg.min_samples:
        reasons.append("INSUFFICIENT_CLEAN_SAMPLES")
    return PromotionGateResult(
        eligible=not reasons,
        clean_samples=clean,
        stale_samples=stale,
        unclassified_samples=unclassified,
        disagreement_samples=disagreements,
        total_samples=len(rows),
        duplicate_keys=duplicate_keys,
        blocking_reasons=tuple(reasons),
    )


def _emit_audit(audit_path: Path | str | None, **receipt: Any) -> None:
    try:
        append_audit_receipt(audit_path, **receipt)
    except (OSError, ValueError) as exc:
        log.warning("canary audit receipt failed: %s", type(exc).__name__)


def resolve_canary_route(
    workflow_name: str,
    log_text: str,
    *,
    db_path: Path | str | None = None,
    config_path: Path | str | None = None,
    audit_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    now_ts: Any = None,
    config: CanaryConfig | None = None,
) -> CanaryRouteDecision:
    """Fresh-read switch + gate per dispatch; fail closed to legacy on any gate error."""
    bucketed = bucket_ci_failure(workflow_name, log_text)
    base = {
        "bucket": bucketed.bucket,
        "fingerprint": bucketed.fingerprint,
    }
    kill_switch_on = False
    code = ""
    try:
        cfg = config or load_canary_config(config_path, env=env)
        if type(cfg.enabled) is not bool:
            raise CanaryConfigError("INVALID_KILL_SWITCH_TYPE")
        kill_switch_on = cfg.enabled
        if not cfg.enabled:
            decision = CanaryRouteDecision(
                route="legacy_fallback",
                kill_switch_on=False,
                reason_code="KILL_SWITCH_OFF",
                bucket=bucketed.bucket,
                fingerprint=bucketed.fingerprint,
            )
            _emit_audit(
                audit_path,
                event="kill_switch_off_rollback",
                route=decision.route,
                kill_switch_on=False,
                gate_eligible=False,
                clean_samples=0,
                reason_code=decision.reason_code,
                **base,
            )
            return decision
        gate = evaluate_promotion_gate(db_path, now_ts=now_ts, config=cfg)
        if gate.eligible:
            decision = CanaryRouteDecision(
                route="canary",
                kill_switch_on=True,
                gate_eligible=True,
                clean_samples=gate.clean_samples,
                reason_code="PROMOTION_GATE_PASSED",
                blocking_reasons=gate.blocking_reasons,
                bucket=bucketed.bucket,
                fingerprint=bucketed.fingerprint,
            )
            event = "canary_enabled"
        else:
            decision = CanaryRouteDecision(
                route="legacy_fallback",
                kill_switch_on=True,
                gate_eligible=False,
                clean_samples=gate.clean_samples,
                reason_code=gate.blocking_reasons[0] if gate.blocking_reasons else "PROMOTION_GATE_BLOCKED",
                blocking_reasons=gate.blocking_reasons,
                bucket=bucketed.bucket,
                fingerprint=bucketed.fingerprint,
            )
            event = "promotion_gate_blocked"
        _emit_audit(
            audit_path,
            event=event,
            route=decision.route,
            kill_switch_on=True,
            gate_eligible=gate.eligible,
            clean_samples=gate.clean_samples,
            reason_code=decision.reason_code,
            **base,
        )
        return decision
    except CanaryGateError as exc:
        code = exc.code
    except OSError:
        code = "CANARY_IO_FAILURE"
    decision = CanaryRouteDecision(
        route="legacy_fallback",
        kill_switch_on=kill_switch_on,
        gate_eligible=False,
        reason_code=code,
        bucket=bucketed.bucket,
        fingerprint=bucketed.fingerprint,
    )
    _emit_audit(
        audit_path,
        event="canary_error_fallback",
        route=decision.route,
        kill_switch_on=kill_switch_on,
        gate_eligible=False,
        clean_samples=0,
        reason_code=code,
        **base,
    )
    return decision
