"""Read-only shadow compare for GET /claims (#4597, epic #4594).

The live answer stays the GitHub/RM check. This module reads the hub claims
mirror beside that answer, logs parity and freshness, and discards the read on
timeout or error. It never writes the mirror, never calls GitHub, and never
changes the response. Live routing cutover is a later slice.

DbC:

* :func:`enabled` — post: true only for an explicit shadow rollout value, or
  when ``CLAIMS_SHADOW_COMPARE`` is unset (the approved default). ``off`` and
  any other token, including ``live``, are off so a mis-set mode cannot cut over.
* :func:`compare` — pre: ``live`` is the GitHub/RM payload already chosen.
  Post: a log record only; ``live`` and ``row`` are not mutated. ``parity`` is
  ``incomparable`` when GitHub did not report ``held`` (never a confirmed
  hold), ``missing`` when the mirror has no row, else ``true``/``false``.
* :func:`observe` — pre: ``live`` is the payload about to be returned. Post:
  never raises and never mutates ``live``. A mirror timeout or read error is
  logged ``fail_open=true`` and dropped. Under pytest, the mirror is not opened
  unless ``CLAIMS_MIRROR_DB`` is set, so the suite cannot touch the operator DB.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from coordination.claims_mirror import DEFAULT_LAG_BUDGET_S, LAG_BUDGET_ENV, get_store

log = logging.getLogger("dashboard.coordination.claims_shadow")

# Separate from the request pool: a hung mirror read must not pin the handler.
# ``Future.result(timeout)`` returns on the budget even when the read ignores cancellation.
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="claims-shadow")

ENV_MODE = "CLAIMS_SHADOW_COMPARE"
ENV_TIMEOUT = "CLAIMS_SHADOW_COMPARE_TIMEOUT_S"
DEFAULT_TIMEOUT_S = 0.25
MIN_TIMEOUT_S = 0.01
MAX_TIMEOUT_S = 1.0
_ON = frozenset({"1", "true", "yes", "on", "shadow"})
_LINE_KEYS = (
    "outcome",
    "repo",
    "issue",
    "parity",
    "mirror_found",
    "github_held",
    "mirror_held",
    "age_sec",
    "stale",
    "as_of",
    "fail_open",
    "error",
)


def enabled() -> bool:
    """Shadow compare is on unless the env token explicitly turns it off."""
    return os.environ.get(ENV_MODE, "shadow").strip().lower() in _ON


def timeout_s() -> float:
    """Request budget for the mirror read. Clamped so a bad env cannot stall GET."""
    raw = os.environ.get(ENV_TIMEOUT, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT_S
    except ValueError:
        value = DEFAULT_TIMEOUT_S
    if not math.isfinite(value):
        value = DEFAULT_TIMEOUT_S
    return min(max(value, MIN_TIMEOUT_S), MAX_TIMEOUT_S)


def compare(live: Mapping[str, Any], row: Mapping[str, Any] | None, *, now: float) -> dict[str, Any]:
    """Parity and freshness of ``row`` against the already-chosen GitHub payload."""
    held = live.get("held")
    if held is None:
        parity = "incomparable"
    elif row is None:
        parity = "missing"
    else:
        parity = "true" if _agrees(live, row) else "false"
    record: dict[str, Any] = {
        "parity": parity,
        "mirror_found": row is not None,
        "github_held": _held_token(held),
        "mirror_held": "none",
        "age_sec": "none",
        "stale": "none",
        "as_of": "none",
    }
    if row is None:
        return record
    as_of = float(row["as_of"])
    age = round(max(0.0, float(now) - as_of), 3)
    record.update(
        mirror_held=_held_token(bool(row.get("held"))),
        age_sec=age,
        stale=age > _freshness_budget_s(),
        as_of=as_of,
    )
    return record


async def observe(repo: str, issue: int, live: Mapping[str, Any]) -> None:
    """Log one bounded mirror compare. Fail-open: timeout and errors are logged and dropped."""
    if not enabled() or _skip_unpinned_pytest_db() or live.get("source") == "mirror":
        return  # a read-model answer compared with the read model is not a parity signal
    snapshot = {key: live.get(key) for key in ("held", "agent", "session")}
    try:
        row = await asyncio.to_thread(_read_within, repo, issue, timeout_s())
    except TimeoutError:
        log.warning(_line(outcome="timeout", repo=repo, issue=issue, fail_open=True))
        return
    except Exception as exc:
        log.warning(_line(outcome="error", repo=repo, issue=issue, fail_open=True, error=type(exc).__name__))
        return
    record = compare(snapshot, row, now=time.time())
    log.info(_line(outcome="compared", repo=repo, issue=issue, fail_open=False, **record))


def _read_mirror(repo: str, issue: int) -> dict[str, Any] | None:
    """Local mirror lookup only. Pre: no GitHub client is used. Post: ``None`` when no row."""
    return get_store().get(repo, issue)


def _read_within(repo: str, issue: int, budget: float) -> dict[str, Any] | None:
    """Wait at most ``budget`` seconds. A still-running read is abandoned, not killed."""
    future = _pool.submit(_read_mirror, repo, issue)
    try:
        return future.result(timeout=budget)
    except TimeoutError:
        future.cancel()
        raise


def _agrees(live: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    if bool(live.get("held")) != bool(row.get("held")):
        return False
    for key in ("agent", "session"):
        left = str(live.get(key) or "")
        right = str(row.get(key) or "")
        if left and right and left != right:
            return False
    return True


def _held_token(value: Any) -> str:
    if value is None:
        return "none"
    return "true" if bool(value) else "false"


def _freshness_budget_s() -> float:
    raw = os.environ.get(LAG_BUDGET_ENV, "").strip()
    try:
        return float(raw) if raw else DEFAULT_LAG_BUDGET_S
    except ValueError:
        return DEFAULT_LAG_BUDGET_S


def _skip_unpinned_pytest_db() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) and not os.environ.get("CLAIMS_MIRROR_DB")


def _token(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if any(char.isspace() for char in text) or "=" in text:
        return "redacted"
    return text


def _line(**fields: Any) -> str:
    parts = ["claims shadow-compare"]
    for key in _LINE_KEYS:
        if key in fields:
            parts.append(f"{key}={_token(fields[key])}")
    return " ".join(parts)
