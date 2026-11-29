"""Opt-in shadow advisory for one merge-queue check (#4684).

This module predicts, *before* CI runs, whether the ``hold-label-gate`` check
from ``.github/workflows/ci-standard.yml`` will pass or fail, using only the
current PR's labels. The prediction is recorded to a silent, append-only JSONL
file keyed by ``(repo, merge_group_sha, check, attempt)`` so that later passes
can measure false alarms, missed failures, and abstentions against the
authoritative CI result.

The advisory is deliberately non-blocking: it never changes ``pre_pr``'s exit
code and never posts comments or opens issues. ``python -m scripts.queue_advisory
--summary`` renders the offline tallies.
"""

from __future__ import annotations

import argparse
import json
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

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_UNKNOWN = "unknown"

REASON_HOLD_LABEL = "hold-label"
REASON_NO_HOLD_LABEL = "no-hold-label"
REASON_UNAVAILABLE = "unavailable"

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
class Summary:
    """Offline tallies for a single shadowed check."""

    check: str
    total: int
    verdicts: dict[str, int]
    reason_codes: dict[str, int]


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
    parser.add_argument("--summary", action="store_true", help="print offline tallies and exit")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.summary:
        summary = summarize_records(load_records(args.record), ADVISORY_CHECK)
        print(render_summary(summary))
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
