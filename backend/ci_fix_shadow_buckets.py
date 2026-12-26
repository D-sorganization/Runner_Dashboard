"""Deterministic CI-failure bucketing in shadow mode (#5304, pilot PR 1 of 2).

:func:`bucket_ci_failure` is pure: ordered rules map a failing job's log to one bucket and a
fingerprint of its cause, so reruns and other PRs hitting the same cause get the same key.
:func:`record_shadow_sample` stores what the bucketer *would* have said next to the live
``failure_type``. Nothing here feeds routing, prompts, caps or locks.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote

import ci_fix_dispatch
from time_utils import utc_now_iso

log = logging.getLogger("dashboard.ci_fix_shadow_buckets")

UNCLASSIFIED = "unclassified"
# First match wins. Infra precedes tests, as in the live classifier: a runner fault also fails tests.
_BUCKET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("merge_conflict", re.compile(r"^CONFLICT \(|Automatic merge failed")),
    ("runner_infra", re.compile("|".join(map(re.escape, ci_fix_dispatch.INFRA_LOG_PATTERNS)), re.IGNORECASE)),
    ("test_failure", re.compile(r"^\s*(?:FAILED|FAIL|ERROR)\s+\S")),
    ("timeout", re.compile(r"exceeded the maximum execution time|^\S*\s*Failed: Timeout", re.IGNORECASE)),
    (
        "dependency_install",
        re.compile(r"No matching distribution found|ResolutionImpossible|npm (?:ERR!|error) code E", re.IGNORECASE),
    ),
    ("type_check", re.compile(r"\berror TS\d+:|^\S+:\d+(?::\d+)?: error: .*\[[a-z-]+\]$")),
    ("lint_format", re.compile(r"^Would reformat:|^would reformat |^\S+:\d+:\d+: [A-Z]+\d+ ")),
)
BUCKETS: tuple[str, ...] = (*(name for name, _ in _BUCKET_RULES), UNCLASSIFIED)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z ?")
_VOLATILE = re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{7,40}\b|\d+", re.IGNORECASE)
# Bounds how long a worker thread waits behind another writer before dropping the sample.
_DB_TIMEOUT_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class FailureBucket:
    """One bucketing decision. ``bucket`` is in :data:`BUCKETS`; ``fingerprint`` is 16 hex chars."""

    bucket: str
    fingerprint: str


def _clean_lines(log_text: str) -> list[str]:
    """Log lines without ANSI colour and the GitHub Actions timestamp prefix."""
    return [_LOG_TIMESTAMP.sub("", _ANSI.sub("", line)).rstrip() for line in log_text.splitlines()]


def _fingerprint(bucket: str, evidence: set[str]) -> str:
    return hashlib.sha256("\n".join([bucket, *sorted(evidence)]).encode()).hexdigest()[:16]


def bucket_ci_failure(workflow_name: str, log_text: str) -> FailureBucket:
    """Bucket one failure. Pure: no clock, network, disk or model.

    Post: equal causes give equal results whatever the line order, timestamps, run ids or
    workflow; an unclassified failure is keyed by its workflow, so unknowns are never pooled.
    """
    lines = _clean_lines(log_text)
    for bucket, rule in _BUCKET_RULES:
        matched = [line for line in lines if rule.search(line)]
        if bucket == "test_failure":
            # Test ids are the cause; their digits are meaningful, so they are not masked.
            evidence = set(ci_fix_dispatch.extract_failing_test_names("\n".join(matched)))
        else:
            evidence = {_VOLATILE.sub("#", line.strip()) for line in matched}
        if evidence:
            return FailureBucket(bucket, _fingerprint(bucket, evidence))
    return FailureBucket(UNCLASSIFIED, _fingerprint(UNCLASSIFIED, {workflow_name}))


def shadow_db_path() -> Path:
    """Sample store: ``CI_FIX_SHADOW_BUCKET_DB``, else beside the CI-fix audit file."""
    override = os.environ.get("CI_FIX_SHADOW_BUCKET_DB", "").strip()
    return Path(override) if override else ci_fix_dispatch.DEFAULT_AUDIT_PATH.with_name("ci_fix_shadow_buckets.db")


def _connect() -> sqlite3.Connection:
    path = shadow_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=_DB_TIMEOUT_SECONDS, isolation_level=None)
    db.execute(
        "CREATE TABLE IF NOT EXISTS ci_fix_shadow_buckets ("
        "repo TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL, run_id INTEGER NOT NULL, "
        "workflow_name TEXT NOT NULL, live_failure_type TEXT NOT NULL, bucket TEXT NOT NULL, "
        "fingerprint TEXT NOT NULL, recorded_at TEXT NOT NULL, "
        "UNIQUE (repo, pr_number, head_sha, run_id, workflow_name, fingerprint))"
    )
    return db


def _reader_uri(path: Path) -> str:
    """SQLite URI for ``path``; percent-encoding keeps #, ? and % out of the URI grammar."""
    return "file:///" + quote(path.resolve().as_posix().lstrip("/"), safe="/:")


def _connect_reader() -> sqlite3.Connection:
    """Open the sample store read-only (#5403): this never creates or mutates any file."""
    return sqlite3.connect(
        _reader_uri(shadow_db_path()) + "?mode=ro", uri=True, timeout=_DB_TIMEOUT_SECONDS, isolation_level=None
    )


def record_shadow_sample(
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    run_id: int | None,
    workflow_name: str,
    live_failure_type: str,
    log_text: str,
) -> None:
    """Store the bucket this failure would get. Never raises and returns nothing to act on.

    Post: at most one row per observed failure, holding no log text (it may carry secrets).
    """
    try:
        result = bucket_ci_failure(workflow_name, log_text)
        if live_failure_type == "conflict" and result.bucket != "merge_conflict":
            # A conflict dispatch usually carries no log; the live type is the evidence.
            result = FailureBucket("merge_conflict", _fingerprint("merge_conflict", {workflow_name}))
        with closing(_connect()) as db:
            db.execute(
                "INSERT OR IGNORE INTO ci_fix_shadow_buckets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    repo.strip().lower(),
                    pr_number,
                    head_sha.strip().lower(),
                    run_id or 0,
                    workflow_name,
                    live_failure_type,
                    result.bucket,
                    result.fingerprint,
                    utc_now_iso(),
                ),
            )
    except Exception as exc:  # noqa: BLE001 - shadow telemetry must never affect a live dispatch
        log.warning("ci-fix shadow bucketing failed for %s#%d: %s", repo, pr_number, type(exc).__name__)


def submit_shadow_sample(**sample: Any) -> None:
    """Run :func:`record_shadow_sample` on a worker thread. Never blocks the event loop or raises."""
    try:
        asyncio.get_running_loop().run_in_executor(None, partial(record_shadow_sample, **sample))
    except RuntimeError as exc:  # no running loop, or the executor is shutting down
        log.warning("ci-fix shadow sample not submitted: %s", type(exc).__name__)


def _summary_from_groups(rows: list[tuple[Any, Any, Any, Any, Any]]) -> dict[str, Any]:
    """Fold (bucket, live type, count, min, max) rows into the #5305 evidence shape."""
    by_bucket = dict.fromkeys(BUCKETS, 0)
    cross_tab: dict[str, dict[str, int]] = {}
    samples = 0
    first: str | None = None
    last: str | None = None
    for bucket, live_type, count, row_first, row_last in rows:
        by_bucket[bucket] = by_bucket.get(bucket, 0) + count
        cross_tab.setdefault(bucket, {})[live_type] = count
        samples += count
        first = row_first if first is None else min(first, row_first)
        last = row_last if last is None else max(last, row_last)
    return {
        "samples": samples,
        "classified": samples - by_bucket[UNCLASSIFIED],
        "by_bucket": by_bucket,
        "by_bucket_and_live_type": cross_tab,
        "first_recorded_at": first,
        "last_recorded_at": last,
    }


def _sample_groups() -> list[tuple[Any, Any, Any, Any, Any]]:
    """Read counts and recording bounds in one SQLite snapshot. Only writers initialize storage."""
    path = shadow_db_path()
    try:
        path.stat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise sqlite3.OperationalError("cannot inspect shadow sample store") from exc
    try:
        reader = _connect_reader()
    except sqlite3.OperationalError:
        # The store may have been deleted between the stat above and the open; a store
        # that is now missing still reads as empty. Anything still present (a directory,
        # an unreadable file) keeps surfacing as the endpoint's 503.
        if not path.exists():
            return []
        raise
    with closing(reader) as db:
        return db.execute(
            "SELECT bucket, live_failure_type, COUNT(*), MIN(recorded_at), MAX(recorded_at) "
            "FROM ci_fix_shadow_buckets GROUP BY bucket, live_failure_type ORDER BY bucket, live_failure_type"
        ).fetchall()


def shadow_summary() -> dict[str, Any]:
    """Sample evidence for the canary decision (#5305). Read-only; nothing here gates a dispatch.

    Pre: none. A missing store reads as empty without creating files or directories, and an
    existing store opens read-only (#5403).
    Post: counts, cross-tab and the recording span come from one snapshot, so concurrent
    recording cannot mix them; every bucket is present in ``by_bucket`` (zero-filled);
    ``by_bucket_and_live_type`` holds only observed pairs and its cells sum to ``samples``;
    the ``*_recorded_at`` span is ``None`` for an empty store.
    Raises: :class:`sqlite3.Error` when the store cannot be read or holds no sample table,
    which is how unrelated and corrupt databases surface as the endpoint's 503.
    """
    return _summary_from_groups(_sample_groups())
