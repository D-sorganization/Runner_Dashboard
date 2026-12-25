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

Run-level judging is blind to the schedule itself: #5367's loudest symptom was a
272-minute stretch with no run at all, whose neighbouring ticks both scanned
cleanly. So the checker additionally projects the shepherd's cron cadence onto the
window and fails with ``schedule_gap`` when the silence between fired ticks (or
after the last one) exceeds :data:`SCHEDULE_GAP_INTERVAL_FACTOR` intervals, and
with ``zero_runs`` when no scheduled tick fired at all — the disabled-workflow and
silently-skipped-schedule cases that leave no run history to judge (#5367).

This checker is where cross-pass repetition lives: the shepherd pass itself
keeps only in-memory cut streaks plus last-complete scan timestamps, so it
cannot see that the same repo was cut run after run.

    python scripts/check_merge_shepherd_24h.py [--hours 24] [--repo R] [--workflow F]
                                               [--cadence-minutes N]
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

import yaml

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

#: Silence (in cron intervals) tolerated between fired scheduled runs before the lane is
#: declared stalled (#5367). A single skipped tick is ordinary runner contention; the
#: measured outage ran 272 minutes without a run at all, which is 13.6 intervals at the
#: shepherd's 20-minute cadence. A run that never started produces no log and no
#: assessment, so no per-run rule can see it — only the shape of the timeline can.
SCHEDULE_GAP_INTERVAL_FACTOR = 3

#: Widest cadence a lane's cron may imply. Anything broader cannot be projected onto a
#: 24-hour window as a tick count, so it is refused rather than guessed at.
MAX_CRON_INTERVAL_MINUTES = 1440

#: The scheduled shepherd lane whose cron cadence bounds the silence check (#5367). The
#: checker runs from a repository checkout, so the workflow file is readable and is the
#: only place the cadence is authoritative — a hardcoded copy here would go stale the
#: moment the lane is re-timed and then alarm on ordinary ticks.
SHEPHERD_WORKFLOW_PATH = ".github/workflows/merge-shepherd.yml"

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CRON_FIELDS = 5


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


def _require_int_minutes(value: object, *, name: str, low: int, high: int) -> int:
    """Validate a minutes-valued bound.

    Post: returns ``value`` when it is a genuine ``int`` in ``[low, high]``. ``bool`` is
    rejected although it subclasses ``int`` — a flag handed over by mistake would read as
    a 1-minute cadence and alarm on every tick. Raises: TypeError on a wrong type
    (including NaN/inf, which are floats, not minutes), ValueError out of range. A junk
    cadence must fail closed, never be coerced into a bound that silently never trips.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}: {value!r}")
    if not low <= value <= high:
        raise ValueError(f"{name} must be within [{low}, {high}], got {value}")
    return value


def _as_aware_utc(value: object, *, name: str) -> datetime:
    """Validate a timezone-aware timestamp and normalise it to UTC.

    Raises: TypeError on a non-datetime, ValueError on a naive one. A naive stamp would
    be compared against the UTC-anchored window as if it were local and could shrink a
    real silence into a passing one.
    """
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime, got {type(value).__name__}: {value!r}")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be a timezone-aware UTC timestamp, got {value!r}")
    return value.astimezone(UTC)


def cron_minute_interval(cron: str) -> int:
    """Interval in minutes implied by a five-field cron's minute field.

    Post: ``*/N * * * *`` yields ``N``; a fixed minute yields ``60`` (once per hour).
    Raises: ValueError unless the cron repeats inside every hour — a lane scheduled daily
    has no meaningful tick count for a 24h window, and guessing one would fabricate the
    bound the alarm rests on (#5367 §4: the bound must trace to the configured cadence).
    """
    if not isinstance(cron, str):
        raise TypeError(f"cron must be a string, got {type(cron).__name__}: {cron!r}")
    fields = cron.split()
    if len(fields) != _CRON_FIELDS:
        raise ValueError(f"expected a {_CRON_FIELDS}-field cron, got {cron!r}")
    if any(field != "*" for field in fields[1:]):
        raise ValueError(f"only an intra-hour cadence can be projected onto a window: {cron!r}")
    minute = fields[0]
    if minute.startswith("*/"):
        step = minute[2:]
        if not step.isdigit():
            raise ValueError(f"cron step is not a whole number of minutes: {cron!r}")
        return _require_int_minutes(int(step), name="cron interval", low=1, high=MAX_CRON_INTERVAL_MINUTES)
    if minute.isdigit():
        return _require_int_minutes(60, name="cron interval", low=1, high=MAX_CRON_INTERVAL_MINUTES)
    raise ValueError(f"cron minute field is neither */N nor a fixed minute: {cron!r}")


def shepherd_cadence_minutes(workflow: Path | None = None) -> int:
    """Read the scheduled shepherd cadence from its workflow file (single source of truth).

    Pre: ``workflow`` defaults to ``.github/workflows/merge-shepherd.yml`` beside this
    script's repository. Post: the cron interval in minutes. Raises: OSError/ValueError
    when the file or its schedule is absent or unreadable — the bound is then unknown,
    and an alarm must fail closed instead of assuming a cadence it can no longer verify.
    """
    path = Path(workflow) if workflow is not None else _REPO_ROOT / SHEPHERD_WORKFLOW_PATH
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a workflow mapping")
    # YAML 1.1 reads a bare ``on:`` key as boolean True, which is what Actions stores.
    triggers = data.get(True) or data.get("on") or {}
    if not isinstance(triggers, dict):
        raise ValueError(f"{path.name} has no usable trigger block")
    schedule = triggers.get("schedule")
    if not isinstance(schedule, list) or not schedule:
        raise ValueError(f"{path.name} declares no schedule trigger")
    first = schedule[0]
    cron = str(first.get("cron") or "") if isinstance(first, dict) else ""
    if not cron:
        raise ValueError(f"{path.name} schedule entry carries no cron")
    return cron_minute_interval(cron)


def largest_silence_minutes(stamps: Sequence[datetime], *, window_end: datetime) -> float:
    """Longest stretch of the window in which no scheduled run fired.

    Pre: ``stamps`` non-empty, timezone-aware, ``window_end`` aware. Post: the maximum of
    the gaps between consecutive fired ticks and the trailing silence from the newest
    tick to ``window_end``; monotone under removing a stamp, because a stamp the checker
    cannot place in time is skipped upstream and can only widen a silence, never shorten
    one. The leading edge is deliberately excluded: ``gh run list`` is capped by
    ``--limit``, so the oldest visible stamp is a truncation boundary, not evidence.
    """
    end = _as_aware_utc(window_end, name="window_end")
    if not stamps:
        raise ValueError("stamps must be a non-empty sequence of scheduled-run timestamps")
    ordered = sorted(_as_aware_utc(stamp, name="run stamp") for stamp in stamps)
    gaps = [(later - earlier).total_seconds() / 60.0 for earlier, later in zip(ordered, ordered[1:], strict=False)]
    gaps.append((end - ordered[-1]).total_seconds() / 60.0)
    return max(gaps)


def schedule_gap_failures(
    stamps: Sequence[datetime],
    *,
    window_start: datetime,
    window_end: datetime,
    cadence_minutes: object,
    factor: object = SCHEDULE_GAP_INTERVAL_FACTOR,
) -> tuple[str, ...]:
    """Alarm lines for a schedule that stopped producing runs (#5367, spec §1/§7 cases 5+9).

    Pre: ``window_start`` precedes ``window_end``, both timezone-aware;
    ``1 <= cadence_minutes <= MAX_CRON_INTERVAL_MINUTES``; ``factor >= 1``; and the bound
    ``factor * cadence_minutes`` must fit strictly inside the window, else the check could
    never trip and would report a clean pass it has not earned.
    Post: at most one line — ``zero_runs`` naming the expected tick count when no
    scheduled run fired at all, or ``schedule_gap`` naming the observed silence, the
    bound, the cadence it derives from and both window bounds. Returns ``()`` for a
    healthy timeline, and never contradicts :func:`largest_silence_minutes`.
    """
    start = _as_aware_utc(window_start, name="window_start")
    end = _as_aware_utc(window_end, name="window_end")
    if start >= end:
        raise ValueError(f"window_start must precede window_end, got {start!r} >= {end!r}")
    cadence = _require_int_minutes(cadence_minutes, name="cadence_minutes", low=1, high=MAX_CRON_INTERVAL_MINUTES)
    multiplier = _require_int_minutes(factor, name="factor", low=1, high=1000)
    window_minutes = (end - start).total_seconds() / 60.0
    limit_minutes = cadence * multiplier
    if limit_minutes >= window_minutes:
        raise ValueError(
            f"schedule-gap bound {limit_minutes:.0f}m ({multiplier} x {cadence}m cadence) is not "
            f"inside the {window_minutes:.0f}m window: the check could never trip"
        )
    bounds = f"window {start:%Y-%m-%dT%H:%M:%SZ} .. {end:%Y-%m-%dT%H:%M:%SZ}"
    if not stamps:
        expected = int(window_minutes // cadence)
        return (
            f"zero_runs: no scheduled Merge Shepherd run fired in {bounds} "
            f"(expected ~{expected} ticks at a {cadence} min cadence); a disabled workflow or a "
            f"schedule on a non-default branch is silent here (#5367)",
        )
    silence = largest_silence_minutes(stamps, window_end=end)
    if silence <= limit_minutes:
        return ()
    missing = int(silence // cadence)
    return (
        f"schedule_gap: {silence:.0f} min with no scheduled Merge Shepherd run "
        f"(limit {limit_minutes:.0f} min = {multiplier} x {cadence} min cadence, ~{missing} ticks missing) "
        f"in {bounds}; the lane is not dispatching, which no run-level check can see (#5367)",
    )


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
) -> tuple[list[RunAssessment], int, list[datetime]]:
    """Assess completed scheduled runs created in ``(now-hours, now]``.

    Returns ``(assessments, skipped_in_progress, tick_stamps)``. ``tick_stamps`` carries
    the UTC start of *every* scheduled run in the window regardless of status, because a
    run that fired and is still running proves the schedule is alive and must not read as
    silence (#5367). Pre: ``hours > 0``.
    """
    if hours <= 0:
        raise ValueError("hours must be > 0")
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    earliest = moment - timedelta(hours=hours)
    assessments: list[RunAssessment] = []
    tick_stamps: list[datetime] = []
    skipped = 0
    for row in _list_scheduled_runs(repo=repo, workflow=workflow, limit=limit, runner=runner):
        created = str(row.get("createdAt") or "")
        stamp = _parse_ts(created)
        if stamp is None or not (earliest < stamp <= moment):
            continue
        tick_stamps.append(stamp)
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
    return assessments, skipped, tick_stamps


def main(argv: Sequence[str] | None = None) -> int:
    """Exit 0 only when every completed scheduled run in the window is complete *and* the
    schedule itself kept firing."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--now", help="ISO timestamp anchoring the window (default: current UTC)")
    parser.add_argument(
        "--cadence-minutes",
        type=int,
        help="shepherd tick interval; defaults to the cron in .github/workflows/merge-shepherd.yml",
    )
    args = parser.parse_args(argv)
    now = _parse_ts(args.now) if args.now else None
    if args.now and now is None:
        parser.error(f"--now is not an ISO timestamp: {args.now}")
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    window_start = moment - timedelta(hours=args.hours)
    try:
        cadence = (
            args.cadence_minutes
            if args.cadence_minutes is not None
            else shepherd_cadence_minutes(_REPO_ROOT / SHEPHERD_WORKFLOW_PATH)
        )
        assessments, skipped, tick_stamps = assess_window(
            repo=args.repo, workflow=args.workflow, hours=args.hours, limit=args.limit, now=moment
        )
        verdict = evaluate_runs(assessments)
        gap_failures = schedule_gap_failures(
            tick_stamps, window_start=window_start, window_end=moment, cadence_minutes=cadence
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "failures": [f"checker error: {exc}"]}, indent=2, sort_keys=True))
        return 1
    failures = (*verdict.failures, *gap_failures)
    max_silence = (
        largest_silence_minutes(tick_stamps, window_end=moment)
        if tick_stamps
        else (moment - window_start).total_seconds() / 60.0
    )
    report = {
        "ok": not failures,
        "failures": list(failures),
        "skipped_in_progress": skipped,
        "scheduled_ticks": len(tick_stamps),
        "cadence_minutes": cadence,
        "schedule_gap_limit_minutes": cadence * SCHEDULE_GAP_INTERVAL_FACTOR,
        "max_silence_minutes": round(max_silence, 1),
        "window_start_utc": f"{window_start:%Y-%m-%dT%H:%M:%SZ}",
        "window_end_utc": f"{moment:%Y-%m-%dT%H:%M:%SZ}",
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
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
