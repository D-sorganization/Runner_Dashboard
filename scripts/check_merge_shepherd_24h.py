#!/usr/bin/env python3
"""Read-only 24h check of scheduled Merge Shepherd coverage (PR #5170 follow-up).

Lists the last 24h of *scheduled* Merge Shepherd workflow runs via the fleet
``gh`` wrapper, reads each run's log, and FAILS (exit 1) unless every scheduled
run shows ``UpstreamDrift`` with ``scan_complete=True``. Also fails — as a
repeated-partial-coverage alert — when any repo is incomplete in 2+ consecutive
scanning runs, and escalates a starvation streak once 3+ consecutive scheduled
runs did no work at all (#5367). In-progress runs are skipped (reported, not
assessed); a window with no completed scheduled runs fails rather than passing
vacuously.

This checker is where cross-pass repetition lives: the shepherd pass itself
keeps only in-memory cut streaks plus last-complete scan timestamps, so it
cannot see that the same repo was cut run after run.

    python scripts/check_merge_shepherd_24h.py [--hours 24] [--repo R] [--workflow F]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

UPSTREAMDRIFT = "D-sorganization/UpstreamDrift"
REPEATED_PARTIAL_THRESHOLD = 2
DEFAULT_REPO = "D-sorganization/Runner_Dashboard"
DEFAULT_WORKFLOW = "merge-shepherd.yml"

_Runner = Callable[..., subprocess.CompletedProcess[str]]

_LEDGER_AFTER_REPO = re.compile(
    r'"repo"\s*:\s*"(?P<repo>[^"]+)"[^}]{0,600}?"scan_complete"\s*:\s*(?P<value>true|false)'
)
_SCAN_BEFORE_REPO = re.compile(r'"scan_complete"\s*:\s*(?P<value>true|false)[^}]{0,600}?"repo"\s*:\s*"(?P<repo>[^"]+)"')
_TABLE_ROW = re.compile(
    r"\|\s*(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s*\|[^|]*\|[^|]*\|\s*(?P<value>true|false)\s*\|"
)
#: The run-age guard record printed in a refusal payload, e.g. ``"guard": "run_age_clock"``
#: followed by ``"status": "clock_future"`` (payload keys are sorted).
_RUN_AGE_GUARD = re.compile(r'"guard"\s*:\s*"run_age_clock"[^}]{0,400}?"status"\s*:\s*"(?P<status>[a-z_]+)"')
#: Run-age verdicts that refuse to start a pass. Such a run never scanned anything, so it
#: must not be judged as partial coverage: it is its own state (exit 4/5/6 in the pass).
REFUSAL_STATUSES = frozenset({"queue_stale", "clock_unknown", "clock_future"})

#: Consecutive no-work scheduled runs (one per ``*/20`` tick, so ~1h of starvation) at
#: which the per-run refusals escalate into one explicit streak alarm (#5367). The
#: observed outage ran 13 such ticks while each refusal was reported in isolation.
QUEUE_STALE_STREAK_ESCALATION = 3


@dataclass(frozen=True)
class RunAssessment:
    """One scheduled run's parsed ledger: repo full name -> scan_complete.

    ``refusal`` names the run-age verdict that stopped the pass before scanning, or
    ``""`` when the pass ran. A refused run has an empty ledger, and the two must never
    be read the same way.
    """

    run_id: int
    created_at: str
    scan_complete: dict[str, bool] = field(default_factory=dict)
    refusal: str = ""


@dataclass(frozen=True)
class Verdict:
    """Checker outcome. Post: ``ok`` iff ``failures`` is empty."""

    ok: bool
    failures: tuple[str, ...] = ()


def _ledger_from_payload(payload: Any) -> dict[str, bool]:
    """Extract repo -> scan_complete from a decoded payload mapping, else {}."""
    if not isinstance(payload, Mapping):
        return {}
    ledger = payload.get("scan_ledger")
    if not isinstance(ledger, list):
        return {}
    result: dict[str, bool] = {}
    for row in ledger:
        if isinstance(row, Mapping) and isinstance(row.get("repo"), str) and "scan_complete" in row:
            result[str(row["repo"])] = bool(row["scan_complete"])
    return result


def parse_scan_ledger(log_text: str) -> dict[str, bool]:
    """Parse repo -> scan_complete from a workflow-run log.

    Tries, in order: fenced JSON blocks, the whole text as JSON, then
    order-tolerant regexes over the raw log (``gh run view --log`` prefixes
    lines, which breaks spanning JSON), then the step-summary table.
    Pre: ``log_text`` is any string (possibly empty). Post: never raises.
    """
    if not log_text:
        return {}
    for block in re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", log_text, flags=re.DOTALL):
        try:
            parsed = _ledger_from_payload(json.loads(block))
        except ValueError:
            continue
        if parsed:
            return parsed
    try:
        parsed = _ledger_from_payload(json.loads(log_text))
    except ValueError:
        parsed = {}
    if parsed:
        return parsed
    result: dict[str, bool] = {}
    for pattern in (_LEDGER_AFTER_REPO, _SCAN_BEFORE_REPO):
        for match in pattern.finditer(log_text):
            result[match.group("repo")] = match.group("value") == "true"
    if result:
        return result
    for match in _TABLE_ROW.finditer(log_text):
        result[match.group("repo")] = match.group("value") == "true"
    return result


def parse_refusal(log_text: str) -> str:
    """The run-age refusal verdict in a workflow-run log, or ``""`` when the pass ran.

    Pre: ``log_text`` is any string (possibly empty). Post: one of
    :data:`REFUSAL_STATUSES`, or ``""``; never raises.
    """
    if not log_text:
        return ""
    for match in _RUN_AGE_GUARD.finditer(log_text):
        status = match.group("status")
        if status in REFUSAL_STATUSES:
            return status
    return ""


def _worst_refusal_streak(assessments: Sequence[RunAssessment]) -> tuple[int, frozenset[str]]:
    """Length of the longest consecutive no-work refusal streak and its statuses.

    Pre: ``assessments`` chronological. Post: ``(0, frozenset())`` unless some run
    refused; the returned statuses belong to that longest streak only.
    """
    best = 0
    best_statuses: frozenset[str] = frozenset()
    streak = 0
    statuses: set[str] = set()
    for assessment in assessments:
        if assessment.refusal:
            streak += 1
            statuses.add(assessment.refusal)
        else:
            streak = 0
            statuses = set()
        if streak > best:
            best = streak
            best_statuses = frozenset(statuses)
    return best, best_statuses


def evaluate_runs(assessments: Sequence[RunAssessment]) -> Verdict:
    """Judge chronological scheduled-run assessments.

    Failures: no runs at all; any run refused by the run-age guard before scanning
    (reported as its own state, never as success or as partial coverage); one
    ``queue_stale_streak`` escalation once :data:`QUEUE_STALE_STREAK_ESCALATION`
    consecutive runs did no work; any run missing UpstreamDrift or with it
    ``scan_complete=False``; any repo incomplete in
    :data:`REPEATED_PARTIAL_THRESHOLD`+ *scanning* runs with no completed scan between
    (repeated partial coverage alert). A no-work refusal is neither credit nor debit:
    it does not reset a partial streak, because the #5367 outage alternated
    partial/queue_stale and stayed unalarmed under the old reset-on-any-run rule.
    """
    failures: list[str] = []
    if not assessments:
        return Verdict(ok=False, failures=("no scheduled Merge Shepherd runs in window",))
    for assessment in assessments:
        if assessment.refusal:
            failures.append(
                f"run {assessment.run_id}: refused before scanning ({assessment.refusal}); this run never scanned"
            )
            continue
        upstream = assessment.scan_complete.get(UPSTREAMDRIFT)
        if upstream is None:
            failures.append(f"run {assessment.run_id}: UpstreamDrift scan_complete missing from log")
        elif not upstream:
            failures.append(f"run {assessment.run_id}: UpstreamDrift scan_complete=False")
    repos = {repo for assessment in assessments for repo in assessment.scan_complete}
    for repo in sorted(repos):
        streak = 0
        worst = 0
        for assessment in assessments:
            if assessment.refusal:
                continue
            streak = streak + 1 if assessment.scan_complete.get(repo) is False else 0
            worst = max(worst, streak)
        if worst >= REPEATED_PARTIAL_THRESHOLD:
            failures.append(
                f"repeated partial coverage: {repo} scan_complete=False in {worst} consecutive scanning runs"
            )
    streak, statuses = _worst_refusal_streak(assessments)
    if streak >= QUEUE_STALE_STREAK_ESCALATION:
        failures.append(
            f"queue_stale_streak escalation: {streak} consecutive scheduled runs exited without scanning "
            f"({'+'.join(sorted(statuses))}); the shepherd lane is starving — escalate runner capacity (#5367)"
        )
    return Verdict(ok=not failures, failures=tuple(failures))


def _default_gh() -> str:
    """Fleet gh wrapper first (``MERGE_SHEPHERD_GH`` overrides), else ``gh`` on PATH."""
    override = os.environ.get("MERGE_SHEPHERD_GH", "").strip()
    if override:
        return override
    fleet = Path.home() / ".claude" / "fleet-gh" / "bin" / "gh.cmd"
    if fleet.is_file():
        return str(fleet)
    return shutil.which("gh") or "gh"


def _run_gh(args: Sequence[str], *, runner: _Runner | None = None) -> subprocess.CompletedProcess[str]:
    """Run one ``gh`` command.

    Post: on a stall the raise is the ``OSError`` this module's callers document —
    ``subprocess.TimeoutExpired`` is a ``SubprocessError``, not an ``OSError``, and a
    hung call on a starved runner must not traceback out of the scheduled alarm (#5367).
    """
    run = runner or subprocess.run
    try:
        return run([_default_gh(), *args], capture_output=True, text=True, timeout=120, check=False)
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"gh {args[0] if args else ''} timed out after 120s") from exc


def _list_scheduled_runs(
    *, repo: str = DEFAULT_REPO, workflow: str = DEFAULT_WORKFLOW, limit: int = 100, runner: _Runner | None = None
) -> list[dict[str, Any]]:
    """List scheduled runs via ``gh run list``. Raises OSError on gh failure."""
    proc = _run_gh(
        [
            "run",
            "list",
            "--repo",
            repo,
            "--workflow",
            workflow,
            "--event",
            "schedule",
            "--limit",
            str(limit),
            "--json",
            "databaseId,createdAt,event,status,conclusion,headSha",
        ],
        runner=runner,
    )
    if proc.returncode != 0:
        raise OSError(f"gh run list failed ({proc.returncode}): {(proc.stderr or proc.stdout or '').strip()[:400]}")
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        raise OSError(f"gh run list returned invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict) and row.get("event", "schedule") == "schedule"]


def _fetch_run_log(run_id: int, *, repo: str = DEFAULT_REPO, runner: _Runner | None = None) -> str:
    """Fetch one run's log text via ``gh run view --log`` ("" when gh exits nonzero).

    A stalled call raises the :class:`OSError` :func:`_run_gh` documents instead of
    reading as a missing ledger.
    """
    proc = _run_gh(["run", "view", str(run_id), "--repo", repo, "--log"], runner=runner)
    return proc.stdout or "" if proc.returncode == 0 else ""


def _parse_ts(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def assess_window(
    *,
    repo: str = DEFAULT_REPO,
    workflow: str = DEFAULT_WORKFLOW,
    hours: float = 24,
    limit: int = 100,
    now: datetime | None = None,
    runner: _Runner | None = None,
) -> tuple[list[RunAssessment], int]:
    """Assess completed scheduled runs created in ``(now-hours, now]``.

    Returns ``(assessments, skipped_in_progress)``. Pre: ``hours > 0``.
    """
    if hours <= 0:
        raise ValueError("hours must be > 0")
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    earliest = moment - timedelta(hours=hours)
    assessments: list[RunAssessment] = []
    skipped = 0
    for row in _list_scheduled_runs(repo=repo, workflow=workflow, limit=limit, runner=runner):
        created = str(row.get("createdAt") or "")
        stamp = _parse_ts(created)
        if stamp is None or not (earliest < stamp <= moment):
            continue
        if str(row.get("status") or "") != "completed":
            skipped += 1
            continue
        run_id = int(row.get("databaseId") or 0)
        log_text = _fetch_run_log(run_id, repo=repo, runner=runner)
        assessments.append(
            RunAssessment(
                run_id=run_id,
                created_at=created,
                scan_complete=parse_scan_ledger(log_text),
                refusal=parse_refusal(log_text),
            )
        )
    assessments.sort(key=lambda item: item.created_at)
    return assessments, skipped


def main(argv: Sequence[str] | None = None) -> int:
    """Exit 0 only when every completed scheduled run in the window is complete."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--now", help="ISO timestamp anchoring the window (default: current UTC)")
    args = parser.parse_args(argv)
    now = _parse_ts(args.now) if args.now else None
    if args.now and now is None:
        parser.error(f"--now is not an ISO timestamp: {args.now}")
    try:
        assessments, skipped = assess_window(
            repo=args.repo, workflow=args.workflow, hours=args.hours, limit=args.limit, now=now
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "failures": [f"checker error: {exc}"]}, indent=2, sort_keys=True))
        return 1
    verdict = evaluate_runs(assessments)
    report = {
        "ok": verdict.ok,
        "failures": list(verdict.failures),
        "skipped_in_progress": skipped,
        "runs": [
            {
                "run_id": item.run_id,
                "created_at": item.created_at,
                "upstream_complete": item.scan_complete.get(UPSTREAMDRIFT),
                "refusal": item.refusal,
            }
            for item in assessments
        ],
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if verdict.ok else 1


if __name__ == "__main__":
    sys.exit(main())
