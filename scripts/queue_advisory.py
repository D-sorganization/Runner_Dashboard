"""Opt-in shadow advisory for one merge-queue check (#4684).

This module predicts, *before* CI runs, whether the ``hold-label-gate`` check
from ``.github/workflows/ci-standard.yml`` will pass or fail, using only the
current PR's labels. The prediction is recorded to a silent, append-only JSONL
file keyed by ``(repo, merge_group_sha, check, attempt)`` so that later passes
can measure false alarms, missed failures, and abstentions against the
authoritative CI result.

The advisory is deliberately non-blocking: it never changes ``pre_pr``'s exit
code and never posts comments or opens issues. ``python -m scripts.queue_advisory
--summary`` renders the prediction tallies.

A prediction ledger alone cannot answer the panel's guardrail questions, because
a false alarm and a correct call are indistinguishable without the authoritative
CI result. ``--record-outcome`` appends that result to a second append-only
ledger keyed the same way, and ``--reconcile`` pairs the two offline and reports
false alarms, missed failures, abstentions, repeat same-head ejections and p95
added latency against the ``th_f4f5b5f26787`` caps.

Two panel-tracked metrics — review rounds per PR and median time-to-merge — are
PR-level facts no ``(repo, sha, check)`` row can carry. ``--record-pr`` appends
them to a third append-only ledger keyed by ``(repo, pr_number)`` and the same
``--reconcile`` run tallies them offline.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from scripts.hold_label_gate import blocking_hold_labels

ADVISORY_CHECK = "hold-label-gate"
DEFAULT_RECORD_PATH = Path(".queue-advisory", "queue-advisory.jsonl")
DEFAULT_OUTCOME_PATH = Path(".queue-advisory", "queue-outcomes.jsonl")
DEFAULT_PR_RECORD_PATH = Path(".queue-advisory", "queue-prs.jsonl")

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_UNKNOWN = "unknown"

REASON_HOLD_LABEL = "hold-label"
REASON_NO_HOLD_LABEL = "no-hold-label"
REASON_UNAVAILABLE = "unavailable"

#: Normalised authoritative CI outcome for a shadowed check.
CI_SUCCESS = "success"
CI_FAILURE = "failure"
CI_OTHER = "other"

CI_RESULT_ALIASES: dict[str, str] = {
    "success": CI_SUCCESS,
    "passed": CI_SUCCESS,
    "pass": CI_SUCCESS,
    "failure": CI_FAILURE,
    "failed": CI_FAILURE,
    "fail": CI_FAILURE,
}

#: Panel ``th_f4f5b5f26787`` guardrails, kept as code so the pilot stays auditable.
MIN_PAIRED_OBSERVATIONS = 20
FALSE_ALARM_CAP = 0.05
UNKNOWN_CAP = 0.30
LATENCY_P95_CAP_S = 60.0

RunCallable = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Prediction:
    """A pre-CI verdict with a machine-checkable reason code."""

    verdict: str
    reason_code: str
    detail: str = ""


@dataclass(frozen=True)
class Record:
    """One append-only advisory record, keyed by (repo, sha, check, attempt)."""

    timestamp: str
    repo: str
    merge_group_sha: str
    check: str
    attempt: int
    prediction: str
    reason_code: str
    elapsed_s: float

    def as_json_line(self) -> str:
        return json.dumps(asdict(self), sort_keys=True) + "\n"


@dataclass(frozen=True)
class Outcome:
    """The authoritative CI result for one ``(repo, sha, check)`` key.

    Predictions alone cannot answer the panel's guardrail questions: a false
    alarm and a correct call look identical in the prediction ledger. This row
    is what makes the two distinguishable after the fact.
    """

    timestamp: str
    repo: str
    merge_group_sha: str
    check: str
    ci_result: str

    def as_json_line(self) -> str:
        return json.dumps(asdict(self), sort_keys=True) + "\n"


@dataclass(frozen=True)
class PrRecord:
    """PR-level facts for the two metrics no ``(repo, sha, check)`` row can carry.

    ``opened_at``/``merged_at`` are ISO-8601 stamps as read from the PR; an
    empty ``merged_at`` means "not merged yet", which still counts the PR for
    the review-rounds tally but never for time-to-merge.
    """

    timestamp: str
    repo: str
    pr_number: int
    review_rounds: int
    opened_at: str
    merged_at: str

    def as_json_line(self) -> str:
        return json.dumps(asdict(self), sort_keys=True) + "\n"


@dataclass(frozen=True)
class Summary:
    """Offline tallies for a single shadowed check."""

    check: str
    total: int
    verdicts: dict[str, int]
    reason_codes: dict[str, int]


@dataclass(frozen=True)
class Reconciliation:
    """Guardrail tallies over predictions paired with authoritative outcomes."""

    check: str
    predictions: int
    outcomes: int
    paired: int
    judged: int
    unjudgeable: int
    correct: int
    false_alarms: int
    missed_failures: int
    abstentions: int
    false_alarm_rate: float
    unknown_rate: float
    repeat_ejections: int
    elapsed_p95_s: float
    insufficient_observations: bool
    stop_required: bool
    breaches: tuple[str, ...]


@dataclass(frozen=True)
class PrMetrics:
    """Panel-tracked PR-level tallies: review rounds per PR, median time-to-merge."""

    prs_reported: int
    merge_samples: int
    median_time_to_merge_s: float
    median_review_rounds: float
    max_review_rounds: int


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _run(command: list[str], *, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, check=False, cwd=cwd)


# --- the pure decision the advisory shadows --------------------------------


def predict(labels: Iterable[str]) -> Prediction:
    """Predict the hold-label-gate verdict from a PR's labels."""
    blocking = blocking_hold_labels(labels)
    if blocking:
        return Prediction(VERDICT_FAIL, REASON_HOLD_LABEL, f"hold label(s): {', '.join(blocking)}")
    return Prediction(VERDICT_PASS, REASON_NO_HOLD_LABEL, "no blocking hold label")


# --- gh / git access, fail-closed ------------------------------------------


def fetch_pr_labels(repo: str | None = None, *, run: RunCallable = _run) -> list[str] | None:
    """Return the current PR's labels, or ``None`` when no PR is resolvable."""
    command = ["gh", "pr", "view", "--json", "labels", "--jq", "[.labels[].name]"]
    if repo:
        command += ["--repo", repo]
    result = run(command)
    if result.returncode != 0:
        return None
    try:
        labels = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh pr view returned non-JSON: {result.stdout[:80]!r}") from exc
    if not isinstance(labels, list) or not all(isinstance(item, str) for item in labels):
        raise RuntimeError("gh pr view labels payload must be a JSON array of strings")
    return labels


def resolve_repo(*, run: RunCallable = _run) -> str:
    result = run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"])
    return result.stdout.strip() if result.returncode == 0 else ""


def resolve_sha(*, cwd: Path | None = None, run: RunCallable = _run) -> str:
    result = run(["git", "rev-parse", "HEAD"], cwd=str(cwd) if cwd else None)
    return result.stdout.strip() if result.returncode == 0 else ""


# --- append-only JSONL recording -------------------------------------------


def load_records(path: Path) -> list[Record]:
    if not path.exists():
        return []
    records: list[Record] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        records.append(Record(**json.loads(line)))
    return records


def next_attempt(records: Sequence[Record], repo: str, merge_group_sha: str, check: str) -> int:
    count = sum(
        1
        for record in records
        if record.repo == repo and record.merge_group_sha == merge_group_sha and record.check == check
    )
    return count + 1


def append_record(
    path: Path,
    repo: str,
    merge_group_sha: str,
    check: str,
    prediction: Prediction,
    elapsed_s: float,
    *,
    now: Callable[[], str] = utc_now,
) -> Record:
    """Append one record silently; no stdout, no truncation of prior rows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    records = load_records(path)
    attempt = next_attempt(records, repo, merge_group_sha, check)
    record = Record(
        timestamp=now(),
        repo=repo,
        merge_group_sha=merge_group_sha,
        check=check,
        attempt=attempt,
        prediction=prediction.verdict,
        reason_code=prediction.reason_code,
        elapsed_s=elapsed_s,
    )
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(record.as_json_line())
        fh.flush()
    return record


def record_advisory(
    repo: str,
    merge_group_sha: str,
    fetch_labels: Callable[[], list[str] | None],
    *,
    path: Path = DEFAULT_RECORD_PATH,
    now: Callable[[], str] = utc_now,
    clock: Callable[[], float] = time.monotonic,
) -> Record:
    """Fetch labels, predict, and record; abstain (unknown) on any failure."""
    start = clock()
    try:
        labels = fetch_labels()
    except Exception as exc:  # noqa: BLE001 - advisory must never raise
        prediction = Prediction(VERDICT_UNKNOWN, REASON_UNAVAILABLE, f"label fetch failed: {exc}")
    else:
        if labels is None:
            prediction = Prediction(
                VERDICT_UNKNOWN, REASON_UNAVAILABLE, "no pull request resolvable for current branch"
            )
        else:
            prediction = predict(labels)
    elapsed_s = clock() - start
    return append_record(path, repo, merge_group_sha, ADVISORY_CHECK, prediction, elapsed_s, now=now)


# --- offline summary --------------------------------------------------------


def summarize_records(records: Sequence[Record], check: str = ADVISORY_CHECK) -> Summary:
    verdicts: dict[str, int] = {}
    reason_codes: dict[str, int] = {}
    for record in records:
        if record.check != check:
            continue
        verdicts[record.prediction] = verdicts.get(record.prediction, 0) + 1
        reason_codes[record.reason_code] = reason_codes.get(record.reason_code, 0) + 1
    return Summary(
        check=check,
        total=sum(verdicts.values()),
        verdicts=verdicts,
        reason_codes=reason_codes,
    )


def render_summary(summary: Summary) -> str:
    lines = [f"queue-advisory summary for {summary.check} ({summary.total} record(s))", "verdicts:"]
    for verdict in (VERDICT_PASS, VERDICT_FAIL, VERDICT_UNKNOWN):
        lines.append(f"  {verdict}: {summary.verdicts.get(verdict, 0)}")
    lines.append("reason codes:")
    for code in sorted(summary.reason_codes):
        lines.append(f"  {code}: {summary.reason_codes[code]}")
    return "\n".join(lines)


# --- authoritative CI outcomes: the ledger that makes rates computable -----


def normalize_ci_result(raw: str) -> str:
    """Collapse a GitHub conclusion/status string onto ``CI_SUCCESS``/``CI_FAILURE``/``CI_OTHER``.

    Anything the advisory cannot read as a terminal verdict (``cancelled``,
    ``skipped``, ``neutral``, an empty string) is ``CI_OTHER``: it pairs but
    never judges, so a queued or aborted CI run cannot fabricate a false alarm.
    """
    token = (raw or "").strip().lower()
    return CI_RESULT_ALIASES.get(token, CI_OTHER)


def load_outcomes(path: Path) -> list[Outcome]:
    if not path.exists():
        return []
    outcomes: list[Outcome] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        outcomes.append(Outcome(**json.loads(line)))
    return outcomes


def append_outcome(
    path: Path,
    repo: str,
    merge_group_sha: str,
    check: str,
    ci_result: str,
    *,
    now: Callable[[], str] = utc_now,
) -> Outcome:
    """Append the authoritative result silently; prior rows are never rewritten."""
    if ci_result not in {CI_SUCCESS, CI_FAILURE, CI_OTHER}:
        raise ValueError(f"ci_result must be normalised first, got {ci_result!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    outcome = Outcome(
        timestamp=now(),
        repo=repo,
        merge_group_sha=merge_group_sha,
        check=check,
        ci_result=ci_result,
    )
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(outcome.as_json_line())
        fh.flush()
    return outcome


# --- PR-level rows: review rounds per PR and median time-to-merge ----------


def _parse_utc(raw: str) -> datetime | None:
    """Parse an ISO-8601 stamp; a naive one is read as UTC, garbage as ``None``."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _valid_rounds(review_rounds: object) -> bool:
    return isinstance(review_rounds, int) and not isinstance(review_rounds, bool) and review_rounds >= 0


def load_pr_records(path: Path) -> list[PrRecord]:
    if not path.exists():
        return []
    rows: list[PrRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rows.append(PrRecord(**json.loads(line)))
    return rows


def append_pr_record(
    path: Path,
    repo: str,
    pr_number: int,
    review_rounds: int,
    opened_at: str,
    merged_at: str,
    *,
    now: Callable[[], str] = utc_now,
) -> PrRecord:
    """Append one PR-level row silently; nothing is written before validation passes."""
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        raise ValueError(f"pr_number must be a positive int, got {pr_number!r}")
    if not _valid_rounds(review_rounds):
        raise ValueError(f"review_rounds must be a non-negative int, got {review_rounds!r}")
    for stamp in (opened_at, merged_at):
        if stamp and _parse_utc(stamp) is None:
            raise ValueError(f"timestamp must be ISO-8601 or empty, got {stamp!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    row = PrRecord(
        timestamp=now(),
        repo=repo,
        pr_number=pr_number,
        review_rounds=review_rounds,
        opened_at=opened_at,
        merged_at=merged_at,
    )
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(row.as_json_line())
        fh.flush()
    return row


def _median(sorted_values: Sequence[float]) -> float:
    """Middle of an ordered sample; even counts average their two middle values."""
    if not sorted_values:
        return 0.0
    mid = len(sorted_values) // 2
    if len(sorted_values) % 2:
        return float(sorted_values[mid])
    return (sorted_values[mid - 1] + sorted_values[mid]) / 2.0


def _latest_per_pr(rows: Sequence[PrRecord]) -> dict[tuple[str, int], PrRecord]:
    """The last-recorded row per ``(repo, pr_number)``, mirroring attempt pairing."""
    latest: dict[tuple[str, int], PrRecord] = {}
    for row in rows:
        key = (row.repo, row.pr_number)
        current = latest.get(key)
        if current is None or _moment(row.timestamp) >= _moment(current.timestamp):
            latest[key] = row
    return latest


def compute_pr_metrics(rows: Sequence[PrRecord]) -> PrMetrics:
    """Tally the two PR-level panel metrics; never raises, never posts."""
    latest = _latest_per_pr(rows)
    rounds = sorted(row.review_rounds for row in latest.values())
    durations: list[float] = []
    for row in latest.values():
        opened, merged = _parse_utc(row.opened_at), _parse_utc(row.merged_at)
        if opened is not None and merged is not None and merged >= opened:
            durations.append((merged - opened).total_seconds())
    durations.sort()
    return PrMetrics(
        prs_reported=len(latest),
        merge_samples=len(durations),
        median_time_to_merge_s=_median(durations),
        median_review_rounds=_median(rounds),
        max_review_rounds=max(rounds, default=0),
    )


def render_pr_metrics(metrics: PrMetrics) -> str:
    merge = f"{metrics.median_time_to_merge_s:.1f}s" if metrics.merge_samples else "n/a"
    return "\n".join(
        [
            f"queue-advisory PR metrics ({metrics.prs_reported} PR(s) reported)",
            f"  median time-to-merge: {merge} ({metrics.merge_samples} sample(s))",
            f"  review rounds per PR: median {metrics.median_review_rounds:.1f}, max {metrics.max_review_rounds}",
        ]
    )


def _moment(stamp: str) -> datetime:
    """Order a record's stamp; an unreadable one sorts last so it cannot pair early."""
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return datetime.max.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _key(row: Record | Outcome) -> tuple[str, str, str]:
    return (row.repo, row.merge_group_sha, row.check)


def _heads(records: Sequence[Record]) -> dict[tuple[str, str], list[Record]]:
    """Predictions grouped by the head they were taken at."""
    grouped: dict[tuple[str, str], list[Record]] = {}
    for row in records:
        grouped.setdefault((row.repo, row.merge_group_sha), []).append(row)
    return grouped


def pair_predictions(
    records: Sequence[Record], outcomes: Sequence[Outcome]
) -> list[tuple[Record, Outcome]]:
    """Pair every outcome with the highest-attempt prediction at its key, at or before it.

    A head that was re-checked (attempt 2 after an ejection) is judged on the
    prediction that was current when CI finished, not on the first one.
    """
    by_key: dict[tuple[str, str, str], list[Record]] = {}
    for row in records:
        by_key.setdefault(_key(row), []).append(row)

    pairs: list[tuple[Record, Outcome]] = []
    for outcome in outcomes:
        candidates = [
            row
            for row in by_key.get(_key(outcome), ())
            if _moment(row.timestamp) <= _moment(outcome.timestamp)
        ]
        if not candidates:
            continue
        pairs.append((max(candidates, key=lambda row: row.attempt), outcome))
    return pairs


def _percentile(values: Sequence[float], rank: int) -> float:
    """Nearest-rank percentile, so a small sample cannot average away its tail."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(rank / 100 * len(ordered)) - 1)
    return float(ordered[index])


def reconcile_records(
    records: Sequence[Record], outcomes: Sequence[Outcome], check: str = ADVISORY_CHECK
) -> Reconciliation:
    """Score the shadowed check against the panel guardrails; never raises, never posts."""
    predictions = [row for row in records if row.check == check]
    known = [row for row in outcomes if row.check == check]
    pairs = pair_predictions(predictions, known)

    correct = false_alarms = missed_failures = abstentions = unjudgeable = 0
    for prediction, outcome in pairs:
        if outcome.ci_result == CI_OTHER:
            unjudgeable += 1
            continue
        if prediction.prediction == VERDICT_UNKNOWN:
            abstentions += 1
            continue
        expected = VERDICT_PASS if outcome.ci_result == CI_SUCCESS else VERDICT_FAIL
        if prediction.prediction == expected:
            correct += 1
        elif prediction.prediction == VERDICT_FAIL:
            false_alarms += 1
        else:
            missed_failures += 1

    judged = len(pairs) - unjudgeable
    false_alarm_rate = false_alarms / judged if judged else 0.0
    unknown_rate = abstentions / judged if judged else 0.0
    elapsed_p95_s = _percentile([row.elapsed_s for row in predictions], 95)
    insufficient = judged < MIN_PAIRED_OBSERVATIONS
    # One head checked three times is two repeats, not three: it was ejected twice.
    repeat_ejections = sum(max(row.attempt for row in rows) - 1 for rows in _heads(predictions).values())

    breaches: list[str] = []
    if missed_failures:
        breaches.append("missed_failure")
    if not insufficient and false_alarm_rate > FALSE_ALARM_CAP:
        breaches.append("false_alarm_cap")
    if not insufficient and unknown_rate > UNKNOWN_CAP:
        breaches.append("unknown_cap")
    if predictions and elapsed_p95_s > LATENCY_P95_CAP_S:
        breaches.append("latency_cap")

    return Reconciliation(
        check=check,
        predictions=len(predictions),
        outcomes=len(known),
        paired=len(pairs),
        judged=judged,
        unjudgeable=unjudgeable,
        correct=correct,
        false_alarms=false_alarms,
        missed_failures=missed_failures,
        abstentions=abstentions,
        false_alarm_rate=false_alarm_rate,
        unknown_rate=unknown_rate,
        repeat_ejections=repeat_ejections,
        elapsed_p95_s=elapsed_p95_s,
        insufficient_observations=insufficient,
        stop_required=bool(missed_failures),
        breaches=tuple(breaches),
    )


def render_reconciliation(recon: Reconciliation) -> str:
    lines = [
        f"queue-advisory reconciliation for {recon.check}",
        f"predictions: {recon.predictions}",
        f"outcomes: {recon.outcomes}",
        f"paired: {recon.paired} (judged {recon.judged}, unjudgeable {recon.unjudgeable})",
        f"correct: {recon.correct}",
        f"false alarms: {recon.false_alarms}",
        f"missed failures: {recon.missed_failures}",
        f"abstentions: {recon.abstentions}",
        f"false alarm rate: {recon.false_alarm_rate:.3f} (cap {FALSE_ALARM_CAP:.3f})",
        f"unknown rate: {recon.unknown_rate:.3f} (cap {UNKNOWN_CAP:.3f})",
        f"repeat same-head ejections: {recon.repeat_ejections}",
        f"p95 added latency: {recon.elapsed_p95_s:.3f}s (cap {LATENCY_P95_CAP_S:.1f}s)",
        f"observations insufficient: {str(recon.insufficient_observations).lower()}"
        f" (needs {MIN_PAIRED_OBSERVATIONS} judged)",
        f"stop required: {str(recon.stop_required).lower()}",
        f"breaches: {', '.join(recon.breaches) if recon.breaches else 'none'}",
    ]
    return "\n".join(lines)


# --- pre_pr integration point ----------------------------------------------


def run_pre_pr_advisory(
    repo: str | None = None,
    record: str | Path | None = None,
    repository_root: str | Path | None = None,
) -> Record:
    """Run the advisory from pre_pr; never raises, never affects exit code."""
    path = Path(record) if record else DEFAULT_RECORD_PATH
    resolved_repo = repo or os.environ.get("REPOSITORY", "") or resolve_repo()
    resolved_sha = resolve_sha(cwd=Path(repository_root) if repository_root else None)
    if not resolved_sha:
        record_obj = append_record(
            path,
            resolved_repo,
            "",
            ADVISORY_CHECK,
            Prediction(VERDICT_UNKNOWN, REASON_UNAVAILABLE, "no HEAD commit available"),
            0.0,
        )
    else:
        record_obj = record_advisory(
            resolved_repo,
            resolved_sha,
            lambda: fetch_pr_labels(resolved_repo or None),
            path=path,
        )
    print(
        f"queue-advisory: {ADVISORY_CHECK} predicted {record_obj.prediction} "
        f"(reason={record_obj.reason_code}, attempt={record_obj.attempt})"
    )
    return record_obj


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Shadow the hold-label-gate merge-queue check and record a prediction (#4684)."
    )
    parser.add_argument("--repo", help="owner/repo key for the advisory record")
    parser.add_argument("--sha", default="", help="merge_group_sha key (defaults to HEAD)")
    parser.add_argument("--record", type=Path, default=DEFAULT_RECORD_PATH, help="append-only JSONL path")
    parser.add_argument(
        "--outcome-record",
        type=Path,
        default=DEFAULT_OUTCOME_PATH,
        help="append-only JSONL path for authoritative CI outcomes",
    )
    parser.add_argument("--summary", action="store_true", help="print offline tallies and exit")
    parser.add_argument("--reconcile", action="store_true", help="print the guardrail tally and exit")
    parser.add_argument(
        "--record-outcome",
        metavar="CONCLUSION",
        help="authoritative CI conclusion for --sha (success/failure/anything else abstains)",
    )
    parser.add_argument(
        "--pr-record",
        type=Path,
        default=DEFAULT_PR_RECORD_PATH,
        help="append-only JSONL path for PR-level rows",
    )
    parser.add_argument("--record-pr", type=int, metavar="PR_NUMBER", help="append a PR-level row")
    parser.add_argument("--review-rounds", type=int, help="review rounds for --record-pr")
    parser.add_argument("--opened-at", default="", help="ISO-8601 created stamp for --record-pr")
    parser.add_argument("--merged-at", default="", help="ISO-8601 merged stamp for --record-pr")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.reconcile:
        tally = reconcile_records(load_records(args.record), load_outcomes(args.outcome_record))
        print(render_reconciliation(tally))
        print(render_pr_metrics(compute_pr_metrics(load_pr_records(args.pr_record))))
        return 0
    if args.summary:
        summary = summarize_records(load_records(args.record), ADVISORY_CHECK)
        print(render_summary(summary))
        return 0
    if args.record_outcome:
        repo = args.repo or os.environ.get("REPOSITORY", "") or resolve_repo()
        sha = args.sha or resolve_sha()
        outcome = append_outcome(
            args.outcome_record,
            repo,
            sha,
            ADVISORY_CHECK,
            normalize_ci_result(args.record_outcome),
        )
        print(
            f"queue-advisory: recorded {outcome.ci_result} outcome for {sha[:8] or 'unknown sha'}"
            f" (conclusion={args.record_outcome})"
        )
        return 0
    if args.record_pr is not None:
        if args.review_rounds is None:
            parser.error("--record-pr requires --review-rounds")
        repo = args.repo or os.environ.get("REPOSITORY", "") or resolve_repo()
        try:
            row = append_pr_record(
                args.pr_record,
                repo,
                args.record_pr,
                args.review_rounds,
                args.opened_at,
                args.merged_at,
            )
        except ValueError as exc:
            print(f"queue-advisory: rejected PR record: {exc}", file=sys.stderr)
            return 2
        print(f"queue-advisory: recorded PR #{row.pr_number} ({row.review_rounds} review round(s))")
        return 0
    repo = args.repo or os.environ.get("REPOSITORY", "") or resolve_repo()
    sha = args.sha or resolve_sha()
    record = record_advisory(repo, sha, lambda: fetch_pr_labels(repo or None), path=args.record)
    print(
        f"queue-advisory: {ADVISORY_CHECK} predicted {record.prediction} "
        f"(reason={record.reason_code}, attempt={record.attempt})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
