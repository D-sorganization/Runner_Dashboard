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
from pathlib import Path, PureWindowsPath
from typing import Any

import ci_fix_dispatch
from time_utils import utc_now_iso

log = logging.getLogger("dashboard.ci_fix_shadow_buckets")

UNCLASSIFIED = "unclassified"
_FORMAT_PREFIX = r"^(?:Would reformat:|would reformat )"
_SOURCE_BUCKETS = frozenset({"lint_format", "type_check"})
_BUILDKIT_PREFIX = re.compile(r"^\s*#\d+\s+\d+(?:\.\d+)?\s+")
_SOURCE_LOCATION = re.compile(r"^([^:]+?)(?=:\d+:|\(\d+,\d+\):)")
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
    ("lint_format", re.compile(_FORMAT_PREFIX + r"|^\S+:\d+:\d+: [A-Z]+\d+ ")),
)
BUCKETS: tuple[str, ...] = (*(name for name, _ in _BUCKET_RULES), UNCLASSIFIED)

# Pytest appends a reason after the node ID. The same separator can occur inside a parameter ID.
_PYTEST_SUMMARY = re.compile(r"\s*(?:FAILED|ERROR)\s+([^\s:]+\.py(?:::[^\s\[]+(?:\[.*?\])?)?)(?:\s+-\s+.*)?")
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


def _test_evidence(lines: list[str], rule: re.Pattern[str]) -> set[str]:
    """Keep complete pytest IDs in shadow mode and reuse live extraction for other formats."""
    names: set[str] = set()
    for line in lines:
        # Strip build progress only for pytest. The generic extractor would accept "FAILED build".
        if match := _PYTEST_SUMMARY.fullmatch(_BUILDKIT_PREFIX.sub("", line)):
            names.add(match[1])
        elif rule.search(line):
            names.update(ci_fix_dispatch.extract_failing_test_names(line))
    return names


def _normalized_evidence(bucket: str, line: str) -> str:
    """Keep relative source paths intact while masking coordinates and run-specific noise."""
    line = line.strip()
    if bucket in _SOURCE_BUCKETS:
        formatter = re.match(_FORMAT_PREFIX, line)
        if formatter:
            path = line[formatter.end() :].lstrip()
        elif location := _SOURCE_LOCATION.match(line):
            path = location[1]
        else:
            path = ""
        # Absolute paths can contain a different build directory on each run.
        if path and not PureWindowsPath(path).anchor:
            return line if formatter else path + _VOLATILE.sub("#", line[len(path) :])
    return _VOLATILE.sub("#", line)


def _fingerprint(bucket: str, evidence: set[str]) -> str:
    return hashlib.sha256("\n".join([bucket, *sorted(evidence)]).encode()).hexdigest()[:16]


def bucket_ci_failure(workflow_name: str, log_text: str) -> FailureBucket:
    """Bucket one failure. Pure: no clock, network, disk or model.

    Post: equal causes give equal results whatever the line order, timestamps, run ids or
    workflow; an unclassified failure is keyed by its workflow, so unknowns are never pooled.
    """
    lines = _clean_lines(log_text)
    for bucket, rule in _BUCKET_RULES:
        if bucket == "test_failure":
            # Test ids are the cause; their digits are meaningful, so they are not masked.
            evidence = _test_evidence(lines, rule)
        else:
            # Anchored source rules need the path or formatter at the start of the line.
            candidates = (_BUILDKIT_PREFIX.sub("", line) for line in lines) if bucket in _SOURCE_BUCKETS else lines
            evidence = {_normalized_evidence(bucket, line) for line in candidates if rule.search(line)}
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


def record_shadow_sample(
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    run_id: int | None,
    workflow_name: str,
    live_failure_type: str,
    log_text: str,
    conflict_dispatch: bool = False,
) -> None:
    """Store the bucket this failure would get. Never raises and returns nothing to act on.

    Only an explicit merge-conflict dispatch can supply missing Git conflict evidence.
    The live classifier is recorded for comparison and never decides the shadow bucket.
    Post: at most one row per observed failure, holding no log text (it may carry secrets).
    """
    try:
        result = bucket_ci_failure(workflow_name, log_text)
        if conflict_dispatch and result.bucket != "merge_conflict":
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


def _sample_groups() -> list[tuple[str, str, int, str, str]]:
    """Read counts and recording bounds in one SQLite snapshot. Only writers initialize storage."""
    path = shadow_db_path()
    try:
        path.stat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise sqlite3.OperationalError("cannot inspect shadow sample store") from exc

    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=_DB_TIMEOUT_SECONDS)) as db:
        return db.execute(
            "SELECT bucket, live_failure_type, COUNT(*), MIN(recorded_at), MAX(recorded_at) "
            "FROM ci_fix_shadow_buckets GROUP BY 1, 2 ORDER BY 1, 2"
        ).fetchall()


def shadow_summary() -> dict[str, Any]:
    """Sample evidence for the canary decision (#5305). Read-only; nothing here gates a dispatch.

    Post: every bucket is present in ``by_bucket`` (zero-filled); ``by_bucket_and_live_type``
    holds only observed pairs and its cells sum to ``samples``; the ``*_recorded_at`` span is
    ``None`` for an empty store.
    Raises: :class:`sqlite3.Error` when the store cannot be read.
    """
    by_bucket = dict.fromkeys(BUCKETS, 0)
    cross_tab: dict[str, dict[str, int]] = {}
    groups = _sample_groups()
    first = min((start for _, _, _, start, _ in groups), default=None)
    last = max((end for _, _, _, _, end in groups), default=None)
    for bucket, live_type, count, _, _ in groups:
        by_bucket[bucket] = by_bucket.get(bucket, 0) + count
        cross_tab.setdefault(bucket, {})[live_type] = count
    samples = sum(by_bucket.values())
    return {
        "samples": samples,
        "classified": samples - by_bucket[UNCLASSIFIED],
        "by_bucket": by_bucket,
        "by_bucket_and_live_type": cross_tab,
        "first_recorded_at": first,
        "last_recorded_at": last,
    }
