#!/usr/bin/env python3
"""Read-only 24h check of scheduled Merge Shepherd coverage (PR #5170 follow-up).

Lists the last 24h of *scheduled* Merge Shepherd workflow runs via the fleet
``gh`` wrapper, reads each run's log, and FAILS (exit 1) unless every scheduled
run shows ``UpstreamDrift`` with ``scan_complete=True``. Also fails — as a
repeated-partial-coverage alert — when any repo has 2+ consecutive
incomplete scans, and escalates a starvation streak once 3+ consecutive scheduled
runs did no work at all (#5367). In-progress runs are skipped (reported, not
assessed); a window with no completed scheduled runs fails rather than passing
vacuously.

The checker rejects unreadable scheduled-run metadata before fetching logs
(#5400). Every scheduled run in the window needs a valid, unique databaseId,
including live runs (#5415). A single log cannot certify two ticks. A failed
log fetch (``log_unavailable``) and a blank log (``log_empty``) fail their tick
under their own diagnostic, tied to the run ID and exposed in the per-run
JSON, without stopping the other ticks and without accepting partial stdout
or echoing arbitrary CLI output (#5447).

Run-level judging is blind to a silent schedule (#5367): this checker projects
the shepherd's cron cadence onto the window and fails with ``schedule_gap`` when
silence (anchored leading edge, between ticks, or trailing to ``window_end``)
exceeds :data:`SCHEDULE_GAP_INTERVAL_FACTOR` intervals, ``zero_runs`` when no
tick fired, and ``history_truncated`` when ``--limit`` stopped inside the window.

It judges workflow run results too (#5668): a completed run whose ``conclusion`` is not
``success`` fails even with complete scans; a missing/unknown conclusion is a defect.

This checker is where cross-pass repetition lives: the shepherd pass itself
keeps only in-memory cut streaks plus last-complete scan timestamps, so it
cannot see that the same repo was cut run after run.

    python scripts/check_merge_shepherd_24h.py [--hours 24] [--repo R] [--workflow F]
                                               [--cadence-minutes N]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

UPSTREAMDRIFT = "D-sorganization/UpstreamDrift"
REPEATED_PARTIAL_THRESHOLD = 2
DEFAULT_REPO = "D-sorganization/Runner_Dashboard"
DEFAULT_WORKFLOW = "merge-shepherd.yml"

_Runner = Callable[..., subprocess.CompletedProcess[str]]

# gh run view --log adds job, step and timestamp columns to each line.
_GH_PREFIX = re.compile(r"^[^\t\r\n]+\t[^\t\r\n]*\t\d{4}-\d\d-\d\dT[\d:.]+Z ", re.MULTILINE)
_REPORT_START = re.compile(r"^[ \t]*(?:```(?:json)?[ \t]*)?\{", re.MULTILINE)
_LEDGER_KEY = re.compile(r'"scan_ledger"\s*:')
_COMPLETE_OUTCOMES = ("scanned", "retried_ok")
_SUMMARY_COLUMNS = ("repo", "outcome", "scanned_at", "scan_complete", "last_complete_pass_utc", "reason")
_REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
#: The run-age guard record printed in a refusal payload, e.g. ``"guard": "run_age_clock"``
#: followed by ``"status": "clock_future"`` (payload keys are sorted).
_RUN_AGE_GUARD = re.compile(r'"guard"\s*:\s*"run_age_clock"[^}]{0,400}?"status"\s*:\s*"(?P<status>[a-z_]+)"')
#: Run-age verdicts that refuse to start a pass. Such a run never scanned anything, so it
#: must not be judged as partial coverage: it is its own state (exit 4/5/6 in the pass).
REFUSAL_STATUSES = frozenset({"queue_stale", "clock_unknown", "clock_future"})

#: Per-run log-read diagnostics (#5447). A failed fetch and a blank log both
#: fail the tick, but neither may be reported as a readable report that is
#: simply missing its UpstreamDrift row; the three outcomes need different
#: follow-up, so each carries its own token tied to the run ID.
LOG_UNAVAILABLE = "log_unavailable"
LOG_EMPTY = "log_empty"
LOG_DIAGNOSTICS = frozenset({LOG_UNAVAILABLE, LOG_EMPTY})
LOG_ERROR_UNAVAILABLE = "unavailable"
LOG_ERROR_EMPTY = "empty"
LOG_ERRORS = frozenset({LOG_ERROR_UNAVAILABLE, LOG_ERROR_EMPTY})
_LOG_DIAGNOSTIC_TO_ERROR = {LOG_UNAVAILABLE: LOG_ERROR_UNAVAILABLE, LOG_EMPTY: LOG_ERROR_EMPTY}
_LOG_ERROR_TO_DIAGNOSTIC = {error: diagnostic for diagnostic, error in _LOG_DIAGNOSTIC_TO_ERROR.items()}

#: Run statuses that are legitimately live while the window is open and may be
#: skipped. Anything else (``null``, ``""``, unknown values) is unreadable
#: history, not progress, and must fail the check (#5400).
LIVE_STATUSES = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})

#: Completed-run workflow conclusions (#5668); only "success" passes, unknown values are defects.
SUCCESS_CONCLUSION = "success"
TERMINAL_CONCLUSIONS = frozenset(
    {"success", "failure", "neutral", "cancelled", "skipped", "timed_out", "action_required"}
    | {"stale", "startup_failure"}
)

#: Consecutive no-work scheduled runs (one per ``*/20`` tick, so ~1h of starvation) at
#: which the per-run refusals escalate into one explicit streak alarm (#5367). The
#: observed outage ran 13 such ticks while each refusal was reported in isolation.
QUEUE_STALE_STREAK_ESCALATION = 3

#: Silence (in cron intervals) tolerated before declaring the lane stalled (#5367).
SCHEDULE_GAP_INTERVAL_FACTOR = 3

#: Widest intra-day cron interval accepted for window projection.
MAX_CRON_INTERVAL_MINUTES = 1440

#: Single source of truth for the shepherd's scheduled cadence (#5367).
SHEPHERD_WORKFLOW_PATH = ".github/workflows/merge-shepherd.yml"

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CRON_FIELDS = 5


@dataclass(frozen=True)
class RunAssessment:
    """One scheduled run's parsed ledger: repo full name -> scan_complete.

    ``refusal`` names the run-age verdict that stopped the pass before scanning, or
    ``""`` if no refusal was recorded. Only confirmed zero-job cancellations count
    as no work without a refusal. A missing log alone cannot prove starvation.
    ``log_diagnostic`` is :data:`LOG_UNAVAILABLE` or :data:`LOG_EMPTY` when the
    log itself could not be read (#5447), else ``""``; ``log_error`` is the same
    distinction in short form (``"unavailable"`` / ``"empty"``) kept in sync.
    ``conclusion`` is the completed run's workflow conclusion (#5668); ``""`` is
    allowed for direct unit constructions, any other value must be terminal.
    """

    run_id: int
    created_at: str
    scan_complete: dict[str, bool] = field(default_factory=dict)
    refusal: str = ""
    cancelled_before_start: bool = False
    log_diagnostic: str = ""
    log_error: str = ""
    conclusion: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.conclusion, str):
            raise TypeError(f"conclusion must be a string, got {type(self.conclusion).__name__}")
        if self.conclusion and self.conclusion not in TERMINAL_CONCLUSIONS:
            raise ValueError(f"conclusion must be a terminal conclusion, got {self.conclusion!r}")
        if not isinstance(self.log_diagnostic, str):
            raise TypeError(f"log_diagnostic must be a string, got {type(self.log_diagnostic).__name__}")
        if self.log_diagnostic not in LOG_DIAGNOSTICS | {""}:
            raise ValueError(f"log_diagnostic must be one of {sorted(LOG_DIAGNOSTICS)}, got {self.log_diagnostic!r}")
        if not isinstance(self.log_error, str):
            raise TypeError(f"log_error must be a string, got {type(self.log_error).__name__}")
        if self.log_error not in LOG_ERRORS | {""}:
            raise ValueError(f"log_error must be one of {sorted(LOG_ERRORS)}, got {self.log_error!r}")
        derived_error = _LOG_DIAGNOSTIC_TO_ERROR.get(self.log_diagnostic, "")
        derived_diagnostic = _LOG_ERROR_TO_DIAGNOSTIC.get(self.log_error, "")
        if self.log_diagnostic and self.log_error and derived_error != self.log_error:
            raise ValueError("log_diagnostic and log_error must describe the same log outcome")
        object.__setattr__(self, "log_diagnostic", self.log_diagnostic or derived_diagnostic)
        object.__setattr__(self, "log_error", self.log_error or derived_error)

    @property
    def no_work_reason(self) -> str:
        """Keep cancellations separate from the pass's run-age verdicts."""
        return "cancelled" if self.cancelled_before_start else self.refusal


@dataclass(frozen=True)
class Verdict:
    """Checker outcome. Post: ``ok`` iff ``failures`` is empty."""

    ok: bool
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class WindowAssessment:
    """Scheduled runs in ``(window_start, window_end]`` plus leading-edge state.

    ``defects`` holds one diagnostic per unreadable listing row (#5400); a
    non-empty ``defects`` fails the coverage check regardless of the run verdict.
    """

    assessments: list[RunAssessment]
    skipped_in_progress: int
    tick_stamps: list[datetime]
    leading_anchor: datetime | None = None
    truncated: bool = False
    defects: tuple[str, ...] = ()


def _record_scan(result: dict[str, bool], repo: str, complete: bool) -> None:
    """A later row cannot erase a partial or invalid scan for this repository."""
    result[repo] = result.get(repo, True) and complete


def _read_ledger(ledger: list[object], result: dict[str, bool]) -> None:
    """Require true and a successful outcome when present. Older rows omit the outcome."""
    for row in ledger:
        if isinstance(row, Mapping) and isinstance(row.get("repo"), str):
            consistent = "outcome" not in row or row["outcome"] in _COMPLETE_OUTCOMES
            _record_scan(result, row["repo"], consistent and row.get("scan_complete") is True)


def _read_summary(text: str) -> dict[str, bool]:
    """Read the six columns emitted by _step_summary_markdown, including bare row excerpts."""
    result: dict[str, bool] = {}
    accept_rows = True
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("|"):
            accept_rows = True
            continue
        # Reasons may contain escaped pipes. Never search inside a message for a row.
        cells = tuple(cell.strip() for cell in re.split(r"(?<!\\)\|", line[1:-1]))
        if all(cell == "---" for cell in cells):
            continue
        repo = cells[0]
        if not _REPO_NAME.fullmatch(repo):
            # An explicit header takes precedence over the bare-row fallback.
            accept_rows = line.endswith("|") and cells == _SUMMARY_COLUMNS
            continue
        if accept_rows:
            complete = (
                line.endswith("|")
                and len(cells) == len(_SUMMARY_COLUMNS)
                and cells[1] in _COMPLETE_OUTCOMES
                and cells[3] == "true"
            )
            _record_scan(result, repo, complete)
    return result


def _report_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate evidence keys before JSON decoding can overwrite them."""
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields and key in {"scan_ledger", "repo", "scan_complete", "outcome"}:
            raise ValueError(f"duplicate scan field: {key}")
        fields[key] = value
    return fields


def _reports(text: str) -> Iterator[tuple[int, int, Mapping[str, object]]]:
    """Yield non-overlapping JSON reports with offsets into prefix-stripped log text."""
    decoder = json.JSONDecoder(object_pairs_hook=_report_fields)
    end = 0
    for match in _REPORT_START.finditer(text):
        if match.start() < end:
            continue  # Inside a report already consumed, e.g. a nested result.
        try:
            payload, report_end = decoder.raw_decode(text, match.end() - 1)
        except (ValueError, RecursionError):
            continue
        end = report_end
        if isinstance(payload, Mapping):
            yield match.start(), end, payload


def parse_scan_ledger(log_text: str) -> dict[str, bool]:
    """Read complete JSON reports from workflow output, falling back to a summary table.

    Decode each report as a unit so only direct fields of scan_ledger rows count.
    Prefix removal preserves the report's own indentation and JSON string contents.
    """
    text = _GH_PREFIX.sub("", log_text)
    result: dict[str, bool] = {}
    end = 0
    for start, report_end, payload in _reports(text):
        # Unparsed log noise is fine, but a ledger outside a decoded report
        # may contain contradictory evidence. Never certify just the intact part.
        if _LEDGER_KEY.search(text, end, start):
            return {}
        end = report_end
        if "scan_ledger" in payload:
            ledger = payload["scan_ledger"]
            if not isinstance(ledger, list):
                return {}
            _read_ledger(ledger, result)
    if _LEDGER_KEY.search(text, end):
        return {}
    # A table is only an alternative when the log has no JSON ledger at all.
    if not result and not _LEDGER_KEY.search(text):
        return _read_summary(text)
    return result


def _report_refusal(report: Mapping[str, object]) -> str:
    """Only the pass, its run_age field and direct run-age guards can refuse a scan."""
    records: list[Mapping[str, object]] = [report]
    age = report.get("run_age")
    if isinstance(age, Mapping):
        records.append(age)
    guards = report.get("guards")
    if isinstance(guards, list):
        records.extend(g for g in guards if isinstance(g, Mapping) and g.get("guard") == "run_age_clock")
    for record in records:
        status = record.get("status")
        if isinstance(status, str) and status in REFUSAL_STATUSES:
            return status
    return ""


def _fragment_refusal(text: str, start: int, end: int) -> str:
    """Preserve guard evidence in truncated logs outside complete reports."""
    for match in _RUN_AGE_GUARD.finditer(text, start, end):
        status = match.group("status")
        if status in REFUSAL_STATUSES:
            return status
    return ""


def parse_refusal(log_text: str) -> str:
    """Return the first explicit run-age refusal or an empty string for no evidence."""
    text = _GH_PREFIX.sub("", log_text)
    end = 0
    for start, report_end, report in _reports(text):
        refusal = _fragment_refusal(text, end, start) or _report_refusal(report)
        if refusal:
            return refusal
        end = report_end
    return _fragment_refusal(text, end, len(text))


def _worst_no_work_streak(assessments: Sequence[RunAssessment]) -> tuple[int, frozenset[str]]:
    """Length of the longest consecutive no-work streak and its statuses.

    Pre: ``assessments`` chronological. Post: ``(0, frozenset())`` unless some run
    did no work; the returned statuses belong to that longest streak only.
    """
    best = 0
    best_statuses: frozenset[str] = frozenset()
    streak = 0
    statuses: set[str] = set()
    for assessment in assessments:
        if assessment.no_work_reason:
            streak += 1
            statuses.add(assessment.no_work_reason)
        else:
            streak = 0
            statuses = set()
        if streak > best:
            best = streak
            best_statuses = frozenset(statuses)
    return best, best_statuses


def evaluate_runs(assessments: Sequence[RunAssessment]) -> Verdict:
    """Judge chronological scheduled-run assessments.

    Failures: no runs at all; any run cancelled before start or refused before scanning
    (reported as its own state, never as success or as partial coverage); one
    ``queue_stale_streak`` escalation once :data:`QUEUE_STALE_STREAK_ESCALATION`
    consecutive runs did no work; any run missing UpstreamDrift or with it
    ``scan_complete=False``; any repo with
    :data:`REPEATED_PARTIAL_THRESHOLD`+ partial scans without a completed scan of
    that repo between them; any completed run whose conclusion is not ``success``
    (#5668), even when every scan row is complete. An omitted row or a no-work tick
    is neither credit nor debit: it does not reset a partial streak, because the
    #5367 outage alternated partial/queue_stale and stayed unalarmed under the old
    reset-on-any-run rule.
    """
    failures: list[str] = []
    if not assessments:
        return Verdict(ok=False, failures=("no scheduled Merge Shepherd runs in window",))
    for assessment in assessments:
        if assessment.cancelled_before_start:
            failures.append(f"run {assessment.run_id}: cancelled before starting (zero jobs); this run never scanned")
            continue
        if assessment.refusal:
            failures.append(
                f"run {assessment.run_id}: refused before scanning ({assessment.refusal}); this run never scanned"
            )
            continue
        if assessment.conclusion and assessment.conclusion != SUCCESS_CONCLUSION:
            failures.append(
                f"run {assessment.run_id}: workflow conclusion={assessment.conclusion} "
                "(the run result is not success) (#5668)"
            )
        if assessment.log_diagnostic:
            detail = (
                "the log fetch failed, so this tick's coverage is unverified"
                if assessment.log_diagnostic == LOG_UNAVAILABLE
                else "the fetched log was blank, so this tick's coverage is unverified"
            )
            failures.append(
                f"run {assessment.run_id}: UpstreamDrift scan_complete missing from log "
                f"({assessment.log_diagnostic}: {detail}) (#5447)"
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
            if assessment.no_work_reason or repo not in assessment.scan_complete:
                continue
            streak = streak + 1 if assessment.scan_complete[repo] is False else 0
            worst = max(worst, streak)
        if worst >= REPEATED_PARTIAL_THRESHOLD:
            failures.append(
                f"repeated partial coverage: {repo} scan_complete=False in {worst} consecutive scans of this repository"
            )
    streak, statuses = _worst_no_work_streak(assessments)
    if streak >= QUEUE_STALE_STREAK_ESCALATION:
        failures.append(
            f"queue_stale_streak escalation: {streak} consecutive scheduled runs exited without scanning "
            f"({'+'.join(sorted(statuses))}); the shepherd lane is starving — escalate runner capacity (#5367)"
        )
    return Verdict(ok=not failures, failures=tuple(failures))


def _require_int_minutes(value: object, *, name: str, low: int, high: int) -> int:
    """Validate an int in ``[low, high]`` (rejects ``bool``, floats, NaN/inf, out-of-range)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}: {value!r}")
    if not low <= value <= high:
        raise ValueError(f"{name} must be within [{low}, {high}], got {value}")
    return value


def _as_aware_utc(value: object, *, name: str) -> datetime:
    """Validate a timezone-aware datetime and normalise it to UTC."""
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime, got {type(value).__name__}: {value!r}")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be a timezone-aware UTC timestamp, got {value!r}")
    return value.astimezone(UTC)


def cron_minute_interval(cron: str) -> int:
    """Interval in minutes for an intra-hour five-field cron (``*/N * * * *`` or ``M * * * *``)."""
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


def _extract_schedule_cron(text: str) -> str:
    """Extract the first ``on.schedule[].cron`` expression using stdlib only."""
    in_on = False
    schedule_indent: int | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            in_on = bool(re.match(r"^(?:on|'on'|\"on\")\s*:", stripped))
            schedule_indent = None
            continue
        if not in_on:
            continue
        if schedule_indent is None:
            if re.match(r"^schedule\s*:", stripped):
                schedule_indent = indent
            continue
        if indent < schedule_indent or (indent == schedule_indent and not stripped.startswith("-")):
            break
        match = re.match(r"^(?:-\s*)?cron\s*:\s*(.+)$", stripped)
        if match:
            value = match.group(1).strip()
            quoted = re.match(r"^(['\"])(.*?)\1(?:\s+#.*)?$", value)
            return quoted.group(2).strip() if quoted else value.split("#", 1)[0].strip()
    return ""


def shepherd_cadence_minutes(workflow: Path | None = None) -> int:
    """Read the scheduled shepherd cadence from its workflow file (raises on missing/invalid cron)."""
    path = Path(workflow) if workflow is not None else _REPO_ROOT / SHEPHERD_WORKFLOW_PATH
    cron = _extract_schedule_cron(path.read_text(encoding="utf-8"))
    if not cron:
        raise ValueError(f"{path.name} declares no schedule cron")
    return cron_minute_interval(cron)


def largest_silence_minutes(
    stamps: Sequence[datetime], *, window_end: datetime, leading_anchor: datetime | None = None
) -> float:
    """Longest stretch with no scheduled run fired.

    Max of consecutive tick gaps, trailing silence to ``window_end``, and (when
    ``leading_anchor`` is set) leading silence from ``leading_anchor`` to the oldest
    tick. Monotone under removing any in-window stamp when ``leading_anchor`` is fixed;
    when ``leading_anchor is None`` (truncated listing), removing the oldest stamp can
    shrink the measured silence.
    """
    end = _as_aware_utc(window_end, name="window_end")
    if not stamps:
        raise ValueError("stamps must be a non-empty sequence of scheduled-run timestamps")
    ordered = sorted(_as_aware_utc(stamp, name="run stamp") for stamp in stamps)
    gaps = [(later - earlier).total_seconds() / 60.0 for earlier, later in zip(ordered, ordered[1:], strict=False)]
    if leading_anchor is not None:
        anchor = _as_aware_utc(leading_anchor, name="leading_anchor")
        if anchor > end:
            raise ValueError(f"leading_anchor must not follow window_end, got {anchor!r} > {end!r}")
        if anchor <= ordered[0]:
            gaps.append((ordered[0] - anchor).total_seconds() / 60.0)
    gaps.append((end - ordered[-1]).total_seconds() / 60.0)
    return max(gaps)


def schedule_gap_failures(
    stamps: Sequence[datetime],
    *,
    window_start: datetime,
    window_end: datetime,
    cadence_minutes: object,
    factor: object = SCHEDULE_GAP_INTERVAL_FACTOR,
    leading_anchor: datetime | None = None,
    truncated: bool = False,
) -> tuple[str, ...]:
    """Alarm lines for a silent or truncated schedule (#5367).

    Anchors the leading edge on ``leading_anchor`` (newest row ``<= window_start``) when
    supplied, else ``window_start`` when not truncated. When ``truncated=True``, skips
    the leading edge and emits ``history_truncated`` rather than passing silently.
    """
    start = _as_aware_utc(window_start, name="window_start")
    end = _as_aware_utc(window_end, name="window_end")
    if start >= end:
        raise ValueError(f"window_start must precede window_end, got {start!r} >= {end!r}")
    if not isinstance(truncated, bool):
        raise TypeError(f"truncated must be a bool, got {type(truncated).__name__}: {truncated!r}")
    if leading_anchor is not None:
        if truncated:
            raise ValueError("truncated cannot be True when leading_anchor is provided")
        parsed_anchor = _as_aware_utc(leading_anchor, name="leading_anchor")
        if parsed_anchor > start:
            raise ValueError(f"leading_anchor must be <= window_start, got {parsed_anchor!r} > {start!r}")
        anchor: datetime | None = parsed_anchor
    else:
        anchor = None if truncated else start
    cadence = _require_int_minutes(cadence_minutes, name="cadence_minutes", low=1, high=MAX_CRON_INTERVAL_MINUTES)
    multiplier = _require_int_minutes(factor, name="factor", low=1, high=1000)
    window_minutes = (end - start).total_seconds() / 60.0
    limit_minutes = cadence * multiplier
    if limit_minutes >= window_minutes:
        raise ValueError(f"schedule-gap bound {limit_minutes:.0f}m is not inside the {window_minutes:.0f}m window")
    bounds = f"window {start:%Y-%m-%dT%H:%M:%SZ} .. {end:%Y-%m-%dT%H:%M:%SZ}"
    trunc_line = (
        f"history_truncated: listing hit --limit before {start:%Y-%m-%dT%H:%M:%SZ}; "
        f"leading edge of {bounds} unverified — raise --limit (#5367)"
    )
    if not stamps:
        if truncated:
            return (trunc_line,)
        expected = int(window_minutes // cadence)
        return (
            f"zero_runs: no scheduled Merge Shepherd run fired in {bounds} "
            f"(expected ~{expected} ticks, {cadence}m cadence; #5367)",
        )
    failures: list[str] = []
    silence = largest_silence_minutes(stamps, window_end=end, leading_anchor=anchor)
    if silence > limit_minutes:
        missing = int(silence // cadence)
        failures.append(
            f"schedule_gap: {silence:.0f} min with no scheduled Merge Shepherd run "
            f"(limit {limit_minutes:.0f} min = {multiplier} x {cadence} min cadence, ~{missing} ticks missing) "
            f"in {bounds} (#5367)"
        )
    if truncated:
        failures.append(trunc_line)
    return tuple(failures)


def _default_gh() -> str:
    """Fleet gh wrapper first (``MERGE_SHEPHERD_GH`` overrides), else ``gh`` on PATH."""
    override = os.environ.get("MERGE_SHEPHERD_GH", "").strip()
    if override:
        return override
    wrapper = "gh.cmd" if sys.platform == "win32" else "gh"
    fleet = Path.home() / ".claude" / "fleet-gh" / "bin" / wrapper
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
) -> list[Any]:
    """List scheduled runs via ``gh run list``. Raises OSError on gh failure.

    Returns the decoded listing unchanged; :func:`assess_window` filters the
    schedule event and reports unreadable rows so the truncation count cannot
    hide behind a silent filter (#5400).
    """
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
        data = json.loads(proc.stdout or "")
    except ValueError as exc:
        raise OSError(f"gh run list returned invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise OSError("gh run list did not return an array")
    # Rows are validated in assess_window, which reports every unreadable row
    # as a defect (#5400); the raw page length feeds the truncation check.
    return list(data)


class LogUnavailableError(OSError):
    """One run's log could not be fetched (#5447).

    Carries no CLI output: a failed read's stdout/stderr is arbitrary text and
    must never be echoed into the report or accepted as partial evidence.
    """


def _fetch_run_log(run_id: int, *, repo: str = DEFAULT_REPO, runner: _Runner | None = None) -> str:
    """Fetch one run's log text via ``gh run view --log``.

    Raises :class:`LogUnavailableError` when gh exits nonzero — partial stdout
    from a failed read is discarded, never parsed — and the :class:`OSError`
    :func:`_run_gh` documents on a stall. Callers turn either into the
    per-run ``log_unavailable`` diagnostic and keep evaluating other ticks.
    """
    proc = _run_gh(["run", "view", str(run_id), "--repo", repo, "--log"], runner=runner)
    if proc.returncode != 0:
        raise LogUnavailableError(f"gh run view --log failed for run {run_id} ({proc.returncode})")
    return proc.stdout or ""


def _read_run_output(args: list[str], *, runner: _Runner | None) -> str | None:
    """Return successful stdout, even when empty. A failed read has no usable evidence."""
    try:
        proc = _run_gh(args, runner=runner)
    except (OSError, UnicodeError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _has_zero_jobs(run_id: int, *, repo: str, runner: _Runner | None) -> bool:
    """Require explicit evidence across all attempts; an unreadable list proves nothing."""
    output = _read_run_output(
        [
            "api",
            "--method",
            "GET",
            f"repos/{repo}/actions/runs/{run_id}/jobs",
            "-f",
            "filter=all",
            "-F",
            "per_page=1",
        ],
        runner=runner,
    )
    if not output:
        return False
    try:
        data = json.loads(output)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    count = data.get("total_count")
    return type(count) is int and count == 0 and data.get("jobs") == []


def _parse_ts(value: object, *, assume_utc: bool = True) -> datetime | None:
    """Allow naive --now values for compatibility. Run timestamps must identify an instant."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC) if assume_utc else None
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _is_live(row: Mapping[str, Any], index: int) -> bool:
    """Only skip a known nonterminal state with no terminal result."""
    status = row.get("status")
    if status == "completed":
        return False
    if not isinstance(status, str) or status not in LIVE_STATUSES:
        raise ValueError(f"gh run list row {index} has invalid status")
    if row.get("conclusion") not in (None, ""):
        raise ValueError(f"gh run list row {index} has a conclusion with live status")
    return True


def _validated_run_id(value: object) -> int | None:
    """A positive workflow-run id from listing metadata, ``None`` when unreadable.

    Pre: ``value`` is any decoded JSON value (or absent). Post: ``value`` itself
    only when ``type(value) is int and value > 0``; ``bool``, floats, digit
    strings, ``None`` and non-numeric values are rejected so callers never
    fetch a log under a coerced id (#5400, #5401).
    """
    if type(value) is int and value > 0:
        return value
    return None


def assess_window(
    *,
    repo: str = DEFAULT_REPO,
    workflow: str = DEFAULT_WORKFLOW,
    hours: float = 24,
    limit: int = 100,
    now: datetime | None = None,
    runner: _Runner | None = None,
) -> WindowAssessment:
    """Assess completed scheduled runs created in ``(now-hours, now]``.

    Captures ``tick_stamps`` for every scheduled run in the window (including in-progress),
    ``leading_anchor`` as the newest scheduled row at or before ``window_start``, and
    ``truncated=True`` only when the listing reached ``limit`` without a row at or before
    ``window_start``. Unreadable rows and duplicate in-window run IDs
    produce diagnostics in ``defects`` and count toward truncation. Any defect
    prevents all log fetches (#5400, #5415).
    """
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise ValueError(f"hours must be a finite number > 0, got {hours!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be a positive int, got {limit!r}")
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    earliest = moment - timedelta(hours=hours)
    rows = _list_scheduled_runs(repo=repo, workflow=workflow, limit=limit, runner=runner)
    assessments: list[RunAssessment] = []
    tick_stamps: list[datetime] = []
    prior_stamps: list[datetime] = []
    instants: dict[str, datetime] = {}
    defects: list[str] = []
    skipped = 0
    # Phase 1 classifies every row and collects defects (#5400/#5401); phase 2
    # fetches logs only for a clean listing, so no log is ever fetched under a
    # coerced id and an unreadable row cannot hide behind fetched neighbours.
    seen_ids: set[int] = set()
    pending: list[tuple[int, Mapping[str, Any]]] = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, Mapping):
            defects.append(
                f"scheduled run listing row {index} is {type(row).__name__}, not an object: "
                "unreadable scheduled history (#5400)"
            )
            continue
        event = row.get("event")
        # Padded values are as unreadable as blank ones (#5401): without this a
        # ``"schedule "`` row falls through to the event != "schedule" skip and
        # hides an incomplete run instead of recording a defect.
        if not isinstance(event, str) or not event.strip() or event != event.strip():
            defects.append(
                f"scheduled run listing row {index} has invalid event {event!r}: unreadable scheduled history (#5400)"
            )
            continue
        if event != "schedule":
            continue
        stamp = _parse_ts(row.get("createdAt"), assume_utc=False)
        if stamp is None:
            defects.append(
                f"scheduled run {row.get('databaseId')!r}: invalid createdAt {row.get('createdAt')!r}; "
                "the tick cannot be placed in the window (#5400)"
            )
            continue
        if stamp <= earliest:
            prior_stamps.append(stamp)
            continue
        if stamp > moment:
            continue
        tick_stamps.append(stamp)
        instants[row["createdAt"]] = stamp
        try:
            live = _is_live(row, index)
        except ValueError as exc:
            defects.append(f"scheduled run {row.get('databaseId')!r}: {exc} (#5400)")
            continue
        run_id = _validated_run_id(row.get("databaseId"))
        if run_id is None:
            defects.append(
                f"scheduled run with invalid run id (databaseId={row.get('databaseId')!r}): "
                "no log fetched under a coerced id (#5400)"
            )
            continue
        # A live row and a completed row cannot attest to separate ticks
        # with the same identity, regardless of which appears first (#5415).
        if run_id in seen_ids:
            defects.append(f"scheduled run listing row {index} has duplicate databaseId={run_id} (#5415)")
            continue
        seen_ids.add(run_id)
        if live:
            skipped += 1
            continue
        conclusion = row.get("conclusion")
        if not isinstance(conclusion, str) or conclusion not in TERMINAL_CONCLUSIONS:
            defects.append(
                f"scheduled run {run_id}: invalid conclusion {conclusion!r}; completed run result unreadable (#5668)"
            )
            continue
        pending.append((run_id, row))
    if defects:
        assessments = []
        leading_anchor = max(prior_stamps) if prior_stamps else None
        return WindowAssessment(
            assessments=assessments,
            skipped_in_progress=skipped,
            tick_stamps=tick_stamps,
            leading_anchor=leading_anchor,
            truncated=leading_anchor is None and len(rows) >= limit,
            defects=tuple(defects),
        )
    for run_id, row in pending:
        # A failed or blank log fails this tick under its own diagnostic but
        # never stops the remaining ticks from being evaluated (#5447).
        try:
            fetched = _fetch_run_log(run_id, repo=repo, runner=runner)
        except (OSError, UnicodeError):  # undecodable stdout raises a ValueError, not an OSError
            fetched, diagnostic = "", LOG_UNAVAILABLE
        else:
            if not isinstance(fetched, str):
                fetched, diagnostic = "", LOG_UNAVAILABLE
            else:
                diagnostic = LOG_EMPTY if not fetched.strip() else ""
        log_text = fetched if diagnostic == "" else ""
        ledger = parse_scan_ledger(log_text)
        refusal = parse_refusal(log_text)
        cancelled_before_start = (
            row.get("conclusion") == "cancelled"
            and not ledger
            and not refusal
            and _has_zero_jobs(run_id, repo=repo, runner=runner)
        )
        assessments.append(
            RunAssessment(
                run_id=run_id,
                created_at=row["createdAt"],
                scan_complete=ledger,
                refusal=refusal,
                cancelled_before_start=cancelled_before_start,
                # Verified zero-job cancellation is proven without the log and
                # keeps its own state; the log diagnostic only stands alone.
                log_diagnostic="" if cancelled_before_start else diagnostic,
                log_error=("" if cancelled_before_start else _LOG_DIAGNOSTIC_TO_ERROR.get(diagnostic, "")),
                conclusion=str(row["conclusion"]),
            )
        )
    # Preserve fetch order and the reported timestamps. Only streaks need chronological order.
    assessments.sort(key=lambda item: instants[item.created_at])
    leading_anchor = max(prior_stamps) if prior_stamps else None
    truncated = leading_anchor is None and len(rows) >= limit
    return WindowAssessment(
        assessments=assessments,
        skipped_in_progress=skipped,
        tick_stamps=tick_stamps,
        leading_anchor=leading_anchor,
        truncated=truncated,
        defects=tuple(defects),
    )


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
        window = assess_window(repo=args.repo, workflow=args.workflow, hours=args.hours, limit=args.limit, now=moment)
        verdict = evaluate_runs(window.assessments)
        gap_failures = schedule_gap_failures(
            window.tick_stamps,
            window_start=window_start,
            window_end=moment,
            cadence_minutes=cadence,
            leading_anchor=window.leading_anchor,
            truncated=window.truncated,
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "failures": [f"checker error: {exc}"]}, indent=2, sort_keys=True))
        return 1
    failures = (*window.defects, *verdict.failures, *gap_failures)
    effective_anchor = None if window.truncated else (window.leading_anchor or window_start)
    max_silence = (
        largest_silence_minutes(window.tick_stamps, window_end=moment, leading_anchor=effective_anchor)
        if window.tick_stamps
        else (moment - window_start).total_seconds() / 60.0
    )
    report = {
        "ok": not failures,
        "failures": list(failures),
        "skipped_in_progress": window.skipped_in_progress,
        "scheduled_ticks": len(window.tick_stamps),
        "cadence_minutes": cadence,
        "schedule_gap_limit_minutes": cadence * SCHEDULE_GAP_INTERVAL_FACTOR,
        "max_silence_minutes": round(max_silence, 1),
        "history_truncated": window.truncated,
        "window_start_utc": f"{window_start:%Y-%m-%dT%H:%M:%SZ}",
        "window_end_utc": f"{moment:%Y-%m-%dT%H:%M:%SZ}",
        "runs": [
            {
                "run_id": item.run_id,
                "created_at": item.created_at,
                "upstream_complete": item.scan_complete.get(UPSTREAMDRIFT),
                "refusal": item.refusal,
                "log_error": item.log_error,
                "cancelled_before_start": item.cancelled_before_start,
                "log_diagnostic": item.log_diagnostic,
                "conclusion": item.conclusion,
            }
            for item in window.assessments
        ],
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
