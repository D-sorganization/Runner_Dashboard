"""Tests for the PR Closes-link check (Runner_Dashboard#5179)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from scripts.check_pr_closes_link import evaluate_pr_closes_link

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "pr-body-lint.yml"


def test_feat_with_closes_passes() -> None:
    verdict = evaluate_pr_closes_link("feat: add thing", "Closes #5179", [], None, "pull_request")
    assert verdict.passed
    assert verdict.has_closing_link


@pytest.mark.parametrize("keyword", ["Closes", "closes", "Fix", "fix", "Fixes", "Fixed", "Resolves", "Closed"])
def test_closing_synonyms_pass(keyword: str) -> None:
    verdict = evaluate_pr_closes_link("fix(core): bug", f"body\n{keyword} #12", [], None, "pull_request")
    assert verdict.passed


def test_org_qualified_closes_passes() -> None:
    verdict = evaluate_pr_closes_link(
        "feat: x", "Closes D-sorganization/Repository_Management#3281", [], None, "pull_request_target"
    )
    assert verdict.passed


def test_full_url_closes_passes() -> None:
    verdict = evaluate_pr_closes_link(
        "fix: x", "Closes https://github.com/D-sorganization/Runner_Dashboard/issues/5179", [], None, "pull_request"
    )
    assert verdict.passed
    assert verdict.has_closing_link


def test_crlf_body_passes() -> None:
    verdict = evaluate_pr_closes_link("feat: x", "line\r\nCloses #3\r\n", [], None, "pull_request")
    assert verdict.passed


def test_feat_refs_only_fails_without_waiver() -> None:
    verdict = evaluate_pr_closes_link("feat(epic): x", "Refs #5179", [], None, "pull_request")
    assert not verdict.passed
    assert verdict.has_refs_link
    assert not verdict.has_closing_link


def test_feat_refs_only_passes_with_waiver() -> None:
    verdict = evaluate_pr_closes_link("feat: x", "Refs #5179", ["closes-waiver"], None, "pull_request")
    assert verdict.passed


def test_feat_without_link_fails_unless_waiver() -> None:
    assert not evaluate_pr_closes_link("fix: x", "no link", [], None, "pull_request").passed
    assert evaluate_pr_closes_link("fix: x", "no link", ["closes-waiver"], None, "pull_request").passed


@pytest.mark.parametrize(
    "title",
    [
        "chore: x",
        "docs: x",
        "ci: x",
        "meta: x",
        "test: x",
        "refactor: x",
        "build: x",
        "style: x",
        "perf: x",
        "revert: x",
        "release: x",
    ],
)
def test_exempt_prefixes_pass_without_link(title: str) -> None:
    assert evaluate_pr_closes_link(title, "", [], None, "pull_request").passed


@pytest.mark.parametrize("author", ["dependabot[bot]", "renovate[bot]", "Dependabot"])
def test_bot_prs_pass_without_link(author: str) -> None:
    assert evaluate_pr_closes_link("feat(deps): bump", "", [], author, "pull_request").passed


def test_merge_group_is_noop_pass() -> None:
    verdict = evaluate_pr_closes_link("feat: x", "", [], None, "merge_group")
    assert verdict.passed
    assert verdict.reason == "merge_group"


@pytest.mark.parametrize("bad_title", [None, True, 123, b"feat: x"])
def test_non_string_title_rejected(bad_title: object) -> None:
    with pytest.raises(TypeError):
        evaluate_pr_closes_link(bad_title, "Closes #1", [], None, "pull_request")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_body", [None, False, 0, ["Closes #1"]])
def test_non_string_body_rejected(bad_body: object) -> None:
    with pytest.raises(TypeError):
        evaluate_pr_closes_link("feat: x", bad_body, [], None, "pull_request")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_labels", [None, "closes-waiver", [True], [123], 42])
def test_bad_labels_rejected(bad_labels: object) -> None:
    with pytest.raises(TypeError):
        evaluate_pr_closes_link("feat: x", "", bad_labels, None, "pull_request")  # type: ignore[arg-type]


def test_empty_title_and_body_fail_for_feat() -> None:
    assert not evaluate_pr_closes_link("feat: x", "", [], None, "pull_request").passed


def test_forged_pass_claim_without_link_fails() -> None:
    verdict = evaluate_pr_closes_link("feat: x", "verdict=passed reason=closing_link", [], None, "pull_request")
    assert not verdict.passed


def test_workflow_triggers_exclude_merge_group() -> None:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers = data.get("on") or data.get(True) or {}
    assert "merge_group" not in triggers
    assert "pull_request_target" in triggers


def test_workflow_enables_closes_link_report_only() -> None:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = data["jobs"]["lint"]
    uses = job["uses"]
    pin = uses.rsplit("@", 1)[1]
    assert len(pin) == 40 and all(c in "0123456789abcdef" for c in pin)
    assert job["with"]["enforce_closes"] is False


@pytest.mark.parametrize(
    "body",
    [
        "Closes #0",
        "Closes #01",
        "Closes D-sorganization/Runner_Dashboard#0",
        "Closes https://github.com/D-sorganization/Runner_Dashboard/issues/0",
        "Refs #0",
    ],
)
def test_zero_or_leading_zero_issue_number_rejected(body: str) -> None:
    verdict = evaluate_pr_closes_link("feat: x", body, [], None, "pull_request")
    assert not verdict.passed
    assert not verdict.has_closing_link
    assert not verdict.has_refs_link


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_title_body_rejected(bad: float) -> None:
    with pytest.raises(TypeError):
        evaluate_pr_closes_link(bad, "Closes #1", [], None, "pull_request")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        evaluate_pr_closes_link("feat: x", bad, [], None, "pull_request")  # type: ignore[arg-type]
