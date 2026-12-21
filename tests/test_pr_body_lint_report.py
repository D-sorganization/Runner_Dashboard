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
    assert "check=closing_ref pr=9" in out
    assert "outcome=warning" in out
    assert "code=single_closing_ref_required" in out
    assert "::warning::" in out


def test_main_malformed_envelope_emits_error_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A malformed envelope is a typed ERROR state, not an exception and not a warning.

    The emission layer is the contract: a caller must read ``outcome=error`` with
    a fixed code and the stable PR identifier, exactly like any other tool
    failure, so a broken payload cannot be mistaken for a policy warning.
    """
    _env(monkeypatch, "x", "{not json")
    assert ref.main() == 2
    out = capsys.readouterr().out
    assert "::error::check=closing_ref pr=9 outcome=error code=malformed_envelope" in out
    assert "::warning::" not in out


def test_main_lookup_failure_emits_error_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed GitHub lookup is unavailable tooling, distinct from a policy warning."""
    _env(monkeypatch, "Closes #12")

    class _Failed:
        returncode = 1
        stdout = ""
        stderr = "HTTP 500: server error"

    monkeypatch.setattr(ref.subprocess, "run", lambda *args, **kwargs: _Failed())
    assert ref.main() == 2
    out = capsys.readouterr().out
    assert "::error::check=closing_ref pr=9 outcome=error code=lookup_failed" in out
    assert "::warning::" not in out


def test_main_github_verification_failure_emits_error_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed closing-reference verification is an error state, not a warning."""

    class _Done:
        def __init__(self, returncode: int, stdout: str, stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd: list[str], **kwargs: object) -> _Done:
        if "graphql" in cmd:
            return _Done(1, "", "graphql unavailable")
        return _Done(0, json.dumps({"state": "OPEN"}))

    monkeypatch.setattr(ref.subprocess, "run", _fake_run)
    _env(monkeypatch, "Closes #12")
    assert ref.main() == 2
    out = capsys.readouterr().out
    assert "::error::check=closing_ref pr=9 outcome=error code=github_verification_failed" in out
    assert "::warning::" not in out


def test_main_reads_metadata_from_the_event_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The workflow binds PR metadata from GITHUB_EVENT_PATH, never from logged env values."""
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "pull_request": {
                    "number": 9,
                    "body": "no closing reference",
                    "labels": [{"name": "triage"}],
                    "user": {"login": "someone"},
                }
            }
        ),
        encoding="utf-8",
    )
    for key in ("PR_BODY_JSON", "PR_LABELS_JSON", "PR_AUTHOR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    assert ref.main() == 0
    out = capsys.readouterr().out
    assert "check=closing_ref pr=9 outcome=warning code=single_closing_ref_required" in out


def test_main_malformed_event_payload_emits_error_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    event = tmp_path / "event.json"
    event.write_text("{not json", encoding="utf-8")
    monkeypatch.delenv("PR_BODY_JSON", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("PR_NUMBER", "9")
    assert ref.main() == 2
    assert "outcome=error code=malformed_envelope" in capsys.readouterr().out


def _event_file(tmp_path, payload: dict) -> str:
    event = tmp_path / "event.json"
    event.write_text(json.dumps(payload), encoding="utf-8")
    return str(event)


def test_closes_link_event_path_supplies_metadata(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _event_file(
        tmp_path,
        {"pull_request": {"number": 7, "title": "feat: x", "body": "no link", "labels": [], "user": {"login": "u"}}},
    )
    assert closes.main(["--event-path", path, "--pr-number", "7", "--report-only"]) == 0
    out = capsys.readouterr().out
    assert "::warning::closes-link pr=7 outcome=warning reason=missing_link_no_waiver" in out


def test_closes_link_event_path_with_metadata_flags_is_a_contract_error(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _event_file(tmp_path, {"pull_request": {"title": "feat: x"}})
    assert closes.main(["--event-path", path, "--title", "feat: x", "--pr-number", "7"]) == 2
    err = capsys.readouterr().err
    assert "outcome=error kind=event_path_conflicts_with_flags" in err


def test_closes_link_malformed_event_payload_is_an_error(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    event = tmp_path / "event.json"
    event.write_text("{not json", encoding="utf-8")
    assert closes.main(["--event-path", str(event), "--pr-number", "7"]) == 2
    assert "outcome=error kind=event_payload_invalid" in capsys.readouterr().err


def _closes(*argv: str) -> int:
    return closes.main(["--title", "feat: x", "--body", "no link", *argv])


def test_closes_link_report_only_warns_and_exits_zero(capsys) -> None:
    assert _closes("--labels-json", "[]", "--report-only") == 0
    out = capsys.readouterr().out
    assert "::warning::closes-link" in out
    assert "outcome=warning" in out and "reason=missing_link_no_waiver" in out
    assert _closes("--labels-json", "[]") == 1  # enforced mode would still fail


def test_closes_waiver_is_advisory_not_a_silent_pass(capsys: pytest.CaptureFixture[str]) -> None:
    """A waiver belongs to the warning verdict, not the pass verdict (#5203 item 2).

    It honours the gate (exit 0) but the report must say so: outcome=warning
    with reason=closes_waiver, never a bare pass line.
    """
    assert _closes("--labels-json", '["closes-waiver"]', "--report-only") == 0
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "outcome=warning" in out
    assert "reason=closes_waiver" in out


def test_closes_waiver_honoured_in_enforced_mode(capsys: pytest.CaptureFixture[str]) -> None:
    """Enforced mode still honours the waiver (exit 0) but annotates it (#5203 item 2)."""
    assert _closes("--labels-json", '["closes-waiver"]') == 0
    out = capsys.readouterr().out
    assert "::notice::" in out and "outcome=warning" in out and "reason=closes_waiver" in out


def test_three_situations_produce_three_distinct_verdicts() -> None:
    """skipped / warning / error are different outcomes: a skip is not a pass, an
    error is not a warning (#5203 item 2)."""
    assert {closes.Outcome.SKIPPED, closes.Outcome.WARNING, closes.Outcome.ERROR} <= set(closes.Outcome)
    assert len({closes.Outcome.SKIPPED.value, closes.Outcome.WARNING.value, closes.Outcome.ERROR.value}) == 3
    assert closes.outcome_for_reason("closes_waiver") is closes.Outcome.WARNING
    assert closes.outcome_for_reason("missing_link_no_waiver") is closes.Outcome.WARNING
    assert closes.outcome_for_reason("refs_only_no_waiver") is closes.Outcome.WARNING
    assert closes.outcome_for_reason("closing_link") is closes.Outcome.PASS


def test_outcome_map_is_total_over_the_reasons_the_evaluator_emits() -> None:
    """Design by Contract: every reachable reason maps to exactly one Outcome,
    and the map holds no orphans an evaluator could never produce."""
    reachable = {
        closes.evaluate_pr_closes_link("feat: x", "Closes #1", [], None, "pull_request").reason,
        closes.evaluate_pr_closes_link("feat: x", "Refs #1", [], None, "pull_request").reason,
        closes.evaluate_pr_closes_link("feat: x", "no link", [], None, "pull_request").reason,
        closes.evaluate_pr_closes_link("feat: x", "Refs #1", ["closes-waiver"], None, "pull_request").reason,
        closes.evaluate_pr_closes_link("chore: x", "", [], None, "pull_request").reason,
        closes.evaluate_pr_closes_link("feature: x", "", [], None, "pull_request").reason,
        closes.evaluate_pr_closes_link("feat: x", "", [], "renovate[bot]", "pull_request").reason,
        closes.evaluate_pr_closes_link("feat: x", "", [], None, "merge_group").reason,
    }
    assert reachable == frozenset(closes.OUTCOME_BY_REASON)
    assert all(isinstance(closes.outcome_for_reason(reason), closes.Outcome) for reason in reachable)


def test_unknown_situation_is_an_error_not_a_default() -> None:
    """An unmapped reason must raise, never fall through to a default verdict."""
    with pytest.raises(closes.UnknownVerdictReason):
        closes.outcome_for_reason("reason_invented_after_this_test")


def test_unmapped_verdict_reason_exits_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the CLI boundary the unmapped reason surfaces as outcome=error exit 2."""
    monkeypatch.setattr(
        closes, "evaluate_pr_closes_link", lambda *a, **k: closes.Verdict(True, "reason_invented_later")
    )
    assert closes.main(["--title", "feat: x", "--body", "x", "--labels-json", "[]", "--report-only"]) == 2
    assert "outcome=error" in capsys.readouterr().err


def test_tool_error_is_verdict_error_not_warning(capsys: pytest.CaptureFixture[str]) -> None:
    """A contract-violating input exits 2 as outcome=error — a tool error is not a warning."""
    assert _closes("--labels-json", "{not json", "--report-only") == 2
    err = capsys.readouterr().err
    assert "::error::" in err
    assert "outcome=error" in err
    assert "outcome=warning" not in err and "::warning::" not in err


def test_verdict_lines_carry_pr_id_and_never_quote_payload(capsys: pytest.CaptureFixture[str]) -> None:
    """Item 4: log a summary and a stable identifier, not the contributor payload."""
    argv = [
        "--title",
        "feat: SENTINEL-title-6b1e",
        "--body",
        "no link SENTINEL-body-6b1e",
        "--labels-json",
        "[]",
        "--author",
        "SENTINEL-author-6b1e",
        "--pr-number",
        "4242",
        "--report-only",
    ]
    assert closes.main(argv) == 0
    out = capsys.readouterr().out
    assert "pr=4242" in out and "outcome=warning" in out
    for token in ("SENTINEL-title-6b1e", "SENTINEL-body-6b1e", "SENTINEL-author-6b1e"):
        assert token not in out


def test_closing_ref_emits_no_body_text(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The vendored checker's routine lines carry ids, never body-derived repo slugs."""
    _env(monkeypatch, "Closes acme-org/SENTINEL-repo-4a2d#7")
    assert ref.main() == 0
    out = capsys.readouterr().out
    assert "SENTINEL-repo-4a2d" not in out
    assert "check=closing_ref pr=9" in out
    assert "outcome=warning" in out
    assert "code=cross_repo_not_allowed" in out


def test_closing_ref_pass_line_is_structured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A valid reference reports outcome=pass with a fixed code — and still no body text.

    ``subprocess.run`` is stubbed (not ``_lookup_github``): the validator's default
    lookup is bound at definition time, so a module-attribute patch would leak a
    real ``gh api`` call into the test.
    """

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        stdout = (
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "closingIssuesReferences": {
                                    "nodes": [{"number": 12, "repository": {"nameWithOwner": REPO}}]
                                }
                            }
                        }
                    }
                }
            )
            if "graphql" in cmd
            else json.dumps({"state": "OPEN"})
        )

        class _Done:
            returncode: int
            stdout: str
            stderr: str

        done = _Done()
        done.returncode, done.stdout, done.stderr = 0, stdout, ""
        return done

    monkeypatch.setattr(ref.subprocess, "run", _fake_run)
    _env(monkeypatch, "Closes #12")
    assert ref.main() == 0
    out = capsys.readouterr().out
    assert "check=closing_ref pr=9 outcome=pass code=target_open" in out
    assert "::warning::" not in out


@pytest.mark.parametrize("raw", ["{not json", '{"a": 1}', "[1, 2]", '"closes-waiver"'])
def test_labels_json_contract_violation_exits_two(raw: str) -> None:
    assert _closes("--labels-json", raw, "--report-only") == 2
