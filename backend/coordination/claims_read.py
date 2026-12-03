"""Serve GET /claims from the claims read model (#4597, epic #4594).

``CLAIMS_READ_SOURCE=mirror`` routes the default claim read to the webhook-fed
mirror (#4596): a local SQLite lookup with no RM subprocess and no GitHub call.
Any other value, including unset, keeps the live RM path. The live check stays
available as an explicit refresh (``GET /claims/live``), and acquisition
(``POST /claims``) stays on the fenced live path, so a fail-open read can never
produce a second successful reservation.

DbC:

* :func:`source` — post: ``"mirror"`` only for that exact token (case and
  surrounding space ignored); everything else is ``"live"``.
* :func:`read` — post: never raises and never calls GitHub. Every answer carries
  ``source``, ``as_of`` (ISO-8601 UTC or ``None``), ``stale`` and ``age_sec``.
  ``held is True`` only for a fresh mirror row or a cached board session. A
  stale, never-synced, slow or failing read model returns ``available=False``,
  ``held=None``, ``fail_open=True`` and a jittered ``retry_after_s``: callers
  warn and proceed, and must not treat it as a confirmed hold.
"""

from __future__ import annotations

import logging
import math
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from coordination import claims
from coordination.claims_mirror import get_store

log = logging.getLogger("dashboard.coordination.claims_read")

ENV_SOURCE = "CLAIMS_READ_SOURCE"
ENV_TIMEOUT = "CLAIMS_READ_TIMEOUT_S"
ENV_RETRY_AFTER = "CLAIMS_READ_RETRY_AFTER_S"
SOURCE_MIRROR = "mirror"
SOURCE_LIVE = "live"
DEFAULT_TIMEOUT_S = 0.5
MIN_TIMEOUT_S = 0.01
MAX_TIMEOUT_S = 2.0
DEFAULT_RETRY_AFTER_S = 5.0
RETRY_JITTER = 0.5  # retry_after_s is spread over [base, base * 1.5] so clients do not retry in lockstep

# Separate from the request pool: a hung SQLite read must not pin the handler.
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="claims-read")


def source() -> str:
    """``"mirror"`` only for an explicit cutover token; otherwise ``"live"``."""
    token = os.environ.get(ENV_SOURCE, "").strip().lower()
    return SOURCE_MIRROR if token == SOURCE_MIRROR else SOURCE_LIVE


def read(repo: str, issue: int) -> dict[str, Any]:
    """Claim status from the read model under a hard budget. Fail-open, never raises."""
    at = time.time()
    future = _pool.submit(_snapshot, repo, issue, at)
    try:
        return future.result(timeout=_clamped(ENV_TIMEOUT, DEFAULT_TIMEOUT_S, MIN_TIMEOUT_S, MAX_TIMEOUT_S))
    except TimeoutError:
        future.cancel()
        return _fail_open(repo, issue, "timeout", seen=None, at=at)
    except Exception as exc:  # noqa: BLE001 - any read failure must fail open, never block
        return _fail_open(repo, issue, f"error {type(exc).__name__}", seen=None, at=at)


def _snapshot(repo: str, issue: int, at: float) -> dict[str, Any]:
    store = get_store()
    status = store.status(now=at)
    seen = max((v for v in (status["last_delivery_at"], status["last_reconcile_ok_at"]) if v is not None), default=None)
    if seen is None or "webhook_lag" in status["alerts"]:
        return _fail_open(repo, issue, "stale" if seen is not None else "never synced", seen=seen, at=at)
    fresh = _freshness(seen, at, stale=False)
    row = store.get(repo, issue)
    if row is not None and row["held"]:
        return {
            "available": True,
            "held": True,
            "agent": row["agent"],
            "session": row["session"],
            "reason": "held (claims read model)",
            "expires_at": None,
            **fresh,
        }
    board = claims.cached_board_claim(repo, issue)
    if board is not None:
        if board.get("held") is None:
            return {**board, **fresh, "fail_open": True, "retry_after_s": _retry_after()}
        return {**board, **fresh}
    return {"available": True, "held": False, "agent": "", "session": "", "reason": "", "expires_at": None, **fresh}


def _fail_open(repo: str, issue: int, why: str, *, seen: float | None, at: float) -> dict[str, Any]:
    log.warning("claims read-model fail-open repo=%s issue=%d why=%s", repo, issue, why.replace(" ", "_"))
    return {
        "available": False,
        "held": None,
        "reason": f"claims read model {why}; proceed and retry with jitter (fail-open, not a hold)",
        **_freshness(seen, at, stale=True),
        "fail_open": True,
        "retry_after_s": _retry_after(),
    }


def _freshness(seen: float | None, at: float, *, stale: bool) -> dict[str, Any]:
    if seen is None:
        return {"source": SOURCE_MIRROR, "as_of": None, "stale": stale, "age_sec": None}
    as_of = datetime.fromtimestamp(seen, UTC).isoformat().replace("+00:00", "Z")
    return {"source": SOURCE_MIRROR, "as_of": as_of, "stale": stale, "age_sec": round(max(0.0, at - seen), 3)}


def _retry_after() -> float:
    base = _clamped(ENV_RETRY_AFTER, DEFAULT_RETRY_AFTER_S, 1.0, 300.0)
    return round(base * (1.0 + random.uniform(0.0, RETRY_JITTER)), 3)  # noqa: S311 - jitter, not crypto


def _clamped(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    if not math.isfinite(value):
        value = default
    return min(max(value, low), high)
