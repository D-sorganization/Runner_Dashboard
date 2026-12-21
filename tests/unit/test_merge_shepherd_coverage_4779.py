"""#4779: every scheduled Merge shepherd pass must say which repos it actually read.

Live evidence (scheduled run 46300635437, 2026-11-29): the #4767 per-repo retry worked
(UpstreamDrift 504'd on attempt 1, loaded on attempt 2) but the same green run could not
read ``Repository_Management``, ``Gasification_Model`` or ``Tools_Private`` at all, so a
pass that had never looked at three of seven fleet repos presented itself as a clean
fleet-wide sweep. A pass now always emits a per-repo scan ledger plus ``coverage_status``:
``complete`` only when every configured repo was read, otherwise ``partial``.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

if "fcntl" not in sys.modules and importlib.util.find_spec("fcntl") is None:
    sys.modules["fcntl"] = MagicMock()

import pytest
from coordination.merge_shepherd_pass import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    SCAN_FETCH_ERROR,
    SCAN_RETRIED_OK,
    SCAN_SCANNED,
    SCAN_UNREADABLE_ACCESS,
    SHEPHERD_REPOS,
    PassConfig,
    coverage_status_for_ledger,
    holds_gate_failed_payload,
    resolve_hub_holds_policy,
    run_merge_shepherd_pass,
    scanned_repos_from_ledger,
    summary_to_json,
    unreadable_repos_from_ledger,
)

from tests.unit.test_merge_shepherd_fetch_retry_4547 import _RecordingFetch
from tests.unit.test_merge_shepherd_pass import _EMPTY_REPO_PAYLOAD

ACCESS_DENIED = "Resource not accessible by integration"
_REAL_ACCESS_DENIED = f"gh: {ACCESS_DENIED}" + ("\nResource not accessible by integration" * 11)
_FIXED_CLOCK = datetime(2026, 11, 29, 13, 6, 7, tzinfo=UTC)
_STAMP = "2026-11-29T13:06:07Z"
_STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _config(**overrides: Any) -> PassConfig:
    config = PassConfig(live=False, sleep=lambda seconds: None, rng=lambda: 1.0, now=lambda: _FIXED_CLOCK)
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _run(failures: dict[str, str], **config_overrides: Any) -> Any:
    return run_merge_shepherd_pass(
        config=_config(**config_overrides),
        fetch_graphql=_RecordingFetch({name: [OSError(text)] for name, text in failures.items()}),
    )


def _row(summary: Any, repo: str) -> dict[str, Any]:
    return next(row for row in summary.scan_ledger if row["repo"] == f"D-sorganization/{repo}")


# --- (a) a full sweep reports complete coverage, per repo, with timestamps --------------


def test_full_scan_ledgers_every_repo_with_a_utc_timestamp() -> None:
    summary = _run({})
    payload = summary_to_json(summary)

    assert [row["repo"] for row in summary.scan_ledger] == list(SHEPHERD_REPOS)
    assert all(row["outcome"] == SCAN_SCANNED for row in summary.scan_ledger)
    assert all(row["scanned_at"] == _STAMP for row in summary.scan_ledger)
    assert payload["coverage_status"] == COVERAGE_COMPLETE
    assert payload["scanned_repos"] == list(SHEPHERD_REPOS)
    assert payload["unreadable_repos"] == []
    # The ledger records the read, not a verdict, so it cannot leak a queue claim.
    assert set(_row(summary, "Runner_Dashboard")) == {"repo", "outcome", "scanned_at", "reason"}


def test_scanned_at_is_utc_second_precision_even_from_a_shifted_clock() -> None:
    shifted = _FIXED_CLOCK.astimezone(timezone(timedelta(hours=2)))
    summary = _run({}, now=lambda: shifted)

    assert [row["scanned_at"] for row in summary.scan_ledger] == [_STAMP] * len(SHEPHERD_REPOS)


# --- (b) unreadable repos become partial coverage, named, with reasons -----------------


def test_unreadable_repo_is_named_with_reason_and_never_claimed_scanned() -> None:
    """Fail closed: an unreadable repo is neither a scanned repo nor an empty queue."""
    summary = _run({"Repository_Management": _REAL_ACCESS_DENIED})
    payload = summary_to_json(summary)

    assert _row(summary, "Repository_Management") == {
        "repo": "D-sorganization/Repository_Management",
        "outcome": SCAN_UNREADABLE_ACCESS,
        "scanned_at": _STAMP,
        "reason": ACCESS_DENIED,
    }
    assert payload["coverage_status"] == COVERAGE_PARTIAL
    assert "D-sorganization/Repository_Management" not in payload["scanned_repos"]
    assert payload["unreadable_repos"] == [_row(summary, "Repository_Management")]
    assert "D-sorganization/Repository_Management" not in [row["repo"] for row in summary.repos]


def test_fetch_error_repo_is_partial_coverage_and_keeps_its_fatal_text() -> None:
    failures = {"AffineDrift": "gh: HTTP 401: Bad credentials (https://api.github.com/graphql)"}
    summary = _run(failures, fetch_attempts=1)
    payload = summary_to_json(summary)

    assert summary.errors == [f"D-sorganization/AffineDrift: {failures['AffineDrift']}"]
    assert _row(summary, "AffineDrift")["outcome"] == SCAN_FETCH_ERROR
    assert payload["coverage_status"] == COVERAGE_PARTIAL
    assert [row["reason"] for row in payload["unreadable_repos"]] == [
        "HTTP 401: Bad credentials (https://api.github.com/graphql)"
    ]


def test_blank_failure_message_still_yields_a_reason() -> None:
    row = summary_to_json(_run({"Tools": ""}, fetch_attempts=1))["unreadable_repos"][0]

    assert row["outcome"] == SCAN_FETCH_ERROR
    assert row["reason"] == "unspecified fetch failure"


def test_live_partial_sweep_keeps_every_repo_accounted_for() -> None:
    """The run 46300635437 shape: three unreadable repos, the other four read cleanly."""
    payload = summary_to_json(
        _run(dict.fromkeys(("Repository_Management", "Gasification_Model", "Tools_Private"), _REAL_ACCESS_DENIED)),
    )
    unreadable = [row["repo"] for row in payload["unreadable_repos"]]

    assert payload["coverage_status"] == COVERAGE_PARTIAL
    assert sorted(unreadable) == [
        "D-sorganization/Gasification_Model",
        "D-sorganization/Repository_Management",
        "D-sorganization/Tools_Private",
    ]
    assert payload["scanned_repos"] == [
        "D-sorganization/Runner_Dashboard",
        "D-sorganization/UpstreamDrift",
        "D-sorganization/AffineDrift",
        "D-sorganization/Tools",
    ]
    assert len(unreadable) + len(payload["scanned_repos"]) == len(SHEPHERD_REPOS)


def test_retry_outcome_decides_retried_ok_versus_fetch_error() -> None:
    recovered = run_merge_shepherd_pass(
        config=_config(fetch_attempts=2),
        fetch_graphql=_RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 504")]}),
    )
    exhausted = run_merge_shepherd_pass(
        config=_config(fetch_attempts=2),
        fetch_graphql=_RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 504")] * 2}),
    )

    assert _row(recovered, "UpstreamDrift")["outcome"] == SCAN_RETRIED_OK
    assert summary_to_json(recovered)["coverage_status"] == COVERAGE_COMPLETE
    assert summary_to_json(recovered)["fetch_retries"][0]["attempts"] == 2
    assert _row(exhausted, "UpstreamDrift")["outcome"] == SCAN_FETCH_ERROR
    assert summary_to_json(exhausted)["coverage_status"] == COVERAGE_PARTIAL


def test_all_repos_unreadable_is_partial_and_still_fatal() -> None:
    """Preserves #4547's fail-closed all_repos_inaccessible error alongside the status."""
    payload = summary_to_json(_run({repo.rsplit("/", 1)[-1]: _REAL_ACCESS_DENIED for repo in SHEPHERD_REPOS}))

    assert payload["coverage_status"] == COVERAGE_PARTIAL
    assert payload["scanned_repos"] == []
    assert len(payload["unreadable_repos"]) == len(SHEPHERD_REPOS)
    assert payload["errors"] == [f"all_repos_inaccessible:{len(SHEPHERD_REPOS)}"]


def test_holds_gate_failure_reports_partial_coverage() -> None:
    guards: list[dict[str, Any]] = []
    _, reason = resolve_hub_holds_policy(mode="required", dashboard_url="", token="tok", guards=guards)
    assert reason == "holds_unavailable:not_configured"
    payload = holds_gate_failed_payload(live=True, reason=reason, guards=guards)

    assert payload["status"] == "holds_unavailable"
    assert payload["coverage_status"] == COVERAGE_PARTIAL
    assert len(payload["scan_ledger"]) == len(SHEPHERD_REPOS)
    assert all(not row["scan_complete"] for row in payload["scan_ledger"])
    assert payload["scanned_repos"] == []


def test_coverage_status_fails_closed_on_a_short_ledger() -> None:
    scanned = [{"repo": repo, "outcome": SCAN_SCANNED, "scanned_at": _STAMP, "reason": ""} for repo in SHEPHERD_REPOS]
    assert coverage_status_for_ledger([]) == COVERAGE_PARTIAL
    assert coverage_status_for_ledger(scanned) == COVERAGE_COMPLETE
    assert coverage_status_for_ledger(scanned[1:]) == COVERAGE_PARTIAL
    assert coverage_status_for_ledger([*scanned, *scanned[:1]]) == COVERAGE_PARTIAL
    assert scanned_repos_from_ledger(scanned[1:]) == list(SHEPHERD_REPOS[1:])
    assert unreadable_repos_from_ledger(scanned) == []


# --- step summary markdown -------------------------------------------------------------

_EMPTY_REPO_STDOUT = json.dumps({"data": dict(_EMPTY_REPO_PAYLOAD)})


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    failures: dict[str, str],
) -> tuple[int, dict[str, Any], str]:
    """Run the CLI with ``gh`` stubbed so the named repos exit 1 with that stderr."""
    import subprocess

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import merge_shepherd_pass as msp

    def runner(cmd: list[str]) -> object:
        name = next(part.removeprefix("name=") for part in cmd if part.startswith("name="))
        if name in failures:
            return subprocess.CompletedProcess(cmd, 1, "", failures[name])
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    real_graphql = msp._graphql
    step_summary = tmp_path / "step_summary.md"
    # Eligibility needs a trusted clock, so a pass test supplies a fresh one (#5205).
    monkeypatch.setenv("MERGE_SHEPHERD_ENQUEUED_AT", msp.utc_stamp(datetime.now(UTC) - timedelta(minutes=1)))
    monkeypatch.setattr(msp, "_graphql", lambda o, n, **kw: real_graphql(o, n, runner=runner))
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **_k: None)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    monkeypatch.delenv("MERGE_SHEPHERD_LIVE", raising=False)
    code = msp.main(["--repo-root", str(tmp_path), "--json"])
    return code, json.loads(capsys.readouterr().out), step_summary.read_text(encoding="utf-8")


def test_step_summary_tables_every_repo_with_outcome_and_timestamp(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _code, payload, markdown = _run_main(monkeypatch, capsys, tmp_path, {"Tools_Private": _REAL_ACCESS_DENIED})

    assert "| repo | outcome | scanned_at | scan_complete | last_complete_pass_utc | reason |" in markdown
    for repo in SHEPHERD_REPOS:
        assert f"| {repo} |" in markdown
    assert _STAMP_RE.search(markdown)
    assert payload["coverage_status"] == COVERAGE_PARTIAL
    assert "Skipped 1 inaccessible repo(s): D-sorganization/Tools_Private" in markdown


def test_step_summary_partial_coverage_denies_a_clear_fleet_queue(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _code, _payload, markdown = _run_main(
        monkeypatch,
        capsys,
        tmp_path,
        {"Repository_Management": _REAL_ACCESS_DENIED, "Gasification_Model": _REAL_ACCESS_DENIED},
    )
    warning = markdown.split("Fleet queue not verified clear", 1)

    assert len(warning) == 2
    assert "Coverage: **partial**" in markdown
    assert "5/7 repos scanned" in markdown
    assert "Repository_Management" in warning[1]


def test_step_summary_complete_coverage_names_no_gap(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _code, payload, markdown = _run_main(monkeypatch, capsys, tmp_path, {})

    assert payload["coverage_status"] == COVERAGE_COMPLETE
    assert "Coverage: **complete**" in markdown
    assert "7/7 repos scanned" in markdown
    assert "Fleet queue not verified clear" not in markdown
