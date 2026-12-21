"""Behaviour pins for the vendored report-only PR body lint logic."""

from __future__ import annotations

import json

import pytest

from scripts import check_pr_closes_link as closes
from shared_scripts import pr_closing_ref as ref

REPO = "D-sorganization/Runner_Dashboard"


def _validate(body: str, target: dict[str, str] | None = None, *, fail: bool = False):
    def lookup(repo: str, number: int) -> dict[str, str] | None:
        if fail:
            raise RuntimeError("rate limited")
        return target

    return ref.validate_closing_reference(body, repo=REPO, pr_number=9, labels=[], lookup=lookup)


OPEN = {"kind": "issue", "state": "OPEN"}


def test_valid_body_passes() -> None:
    assert _validate("Summary\n\nCloses #12\n", OPEN).valid


@pytest.mark.parametrize("body", ["", "no link here", "Closes #1\nFixes #2", "see #12", "Closes #9"])
def test_malformed_body_is_reported_not_passed(body: str) -> None:
    assert not _validate(body, OPEN).valid


@pytest.mark.parametrize("target", [{"kind": "issue", "state": "CLOSED"}, None, {"kind": "pull"}])
def test_closed_missing_and_pull_targets_are_reported(target: dict[str, str] | None) -> None:
    assert not _validate("Closes #12", target).valid


def test_lookup_failure_is_a_retry_not_a_hard_fail() -> None:
    result = _validate("Closes #12", fail=True)
    assert not result.valid
    assert result.retry


@pytest.mark.parametrize(("repo", "number"), [("bad", 1), ("o/r", 0)])
def test_contract_violations_raise(repo: str, number: int) -> None:
    with pytest.raises(ValueError):
        ref.validate_closing_reference("x", repo=repo, pr_number=number, labels=[])


def _env(monkeypatch: pytest.MonkeyPatch, body: str, labels: str = "[]") -> None:
    for key, value in {
        "GITHUB_REPOSITORY": REPO,
        "PR_BODY_JSON": json.dumps(body),
        "PR_LABELS_JSON": labels,
        "PR_NUMBER": "9",
    }.items():
        monkeypatch.setenv(key, value)


def test_main_warns_but_exits_zero_on_malformed_body(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _env(monkeypatch, "no closing reference")
    assert ref.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("REPORT: ")
    assert "::warning::" in out


def test_main_rejects_malformed_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, "x", "{not json")
    with pytest.raises(ValueError):
        ref.main()


def _closes(*argv: str) -> int:
    return closes.main(["--title", "feat: x", "--body", "no link", *argv])


def test_closes_link_report_only_warns_and_exits_zero(capsys) -> None:
    assert _closes("--labels-json", "[]", "--report-only") == 0
    assert "::warning::closes-link verdict=False" in capsys.readouterr().out
    assert _closes("--labels-json", "[]") == 1  # enforced mode would still fail


def test_closes_waiver_label_is_honoured(capsys) -> None:
    assert _closes("--labels-json", '["closes-waiver"]', "--report-only") == 0
    out = capsys.readouterr().out
    assert "::warning::" not in out
    assert "reason=closes_waiver" in out


@pytest.mark.parametrize("raw", ["{not json", '{"a": 1}', "[1, 2]", '"closes-waiver"'])
def test_labels_json_contract_violation_exits_two(raw: str) -> None:
    assert _closes("--labels-json", raw, "--report-only") == 2
