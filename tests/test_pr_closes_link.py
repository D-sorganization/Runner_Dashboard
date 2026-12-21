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
    assert "pull_request" in triggers
    assert "pull_request_target" not in triggers  # restricted by the public-repo Actions policy


def test_workflow_enables_closes_link_report_only() -> None:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = data["jobs"]["lint"]
    assert "uses" not in job  # vendored: no cross-visibility reusable call
    runs = [str(step.get("run", "")) for step in job["steps"]]
    closes = next(run for run in runs if "scripts.check_pr_closes_link" in run)
    assert "--report-only" in closes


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


# --- Forged-record masking (#5179) -------------------------------------------
#
# A PR body ships a template with an example link inside an HTML comment or a
# fenced snippet. Those are documentation, not a linkage claim, so they must not
# satisfy the rule. Without masking, a body that never references an issue still
# passes simply by quoting the template verbatim.


@pytest.mark.parametrize(
    "body",
    [
        "<!-- Closes #5179 -->\nSummary only.",
        "<!--\nCloses #5179\n-->\nSummary only.",
        "```md\nCloses #5179\n```\nSummary only.",
        "~~~text\nCloses #5179\n~~~\nSummary only.",
        "```yaml\nfixes: D-sorganization/Runner_Dashboard#5179\n```",
        "Put `Closes #5179` in your PR body.",
    ],
)
def test_masked_regions_do_not_satisfy_the_rule(body: str) -> None:
    verdict = evaluate_pr_closes_link("feat: x", body, [], None, "pull_request")
    assert not verdict.passed, f"template text satisfied the rule: {body!r}"
    assert not verdict.has_closing_link
    assert not verdict.has_refs_link


def test_unclosed_comment_inside_fence_does_not_mask_real_link() -> None:
    """Fences are stripped before comments, so example text cannot hide the body.

    An open `<!--` written inside a code sample would, if comments were stripped
    first, swallow every later line — including the real closing link.
    """
    body = "```markdown\n<!-- unclosed template comment\nCloses #1\n```\n\nCloses #5179\n"
    verdict = evaluate_pr_closes_link("feat: x", body, [], None, "pull_request")
    assert verdict.passed
    assert verdict.reason == "closing_link"


def test_real_link_survives_masking_of_surrounding_template() -> None:
    body = "## Template\n<!-- Closes #99 -->\n\nUse `Refs #98` for epics.\n\nCloses #5179\n"
    verdict = evaluate_pr_closes_link("fix: x", body, [], None, "pull_request")
    assert verdict.passed
    assert verdict.reason == "closing_link"


def test_refs_only_inside_fence_still_fails_without_waiver() -> None:
    verdict = evaluate_pr_closes_link("feat: x", "```\nRefs #5179\n```", [], None, "pull_request")
    assert not verdict.has_refs_link
    assert not verdict.passed


def test_unterminated_fence_does_not_credit_a_link() -> None:
    verdict = evaluate_pr_closes_link("feat: x", "Closes #5179\n```\nCloses #9\n", [], None, "pull_request")
    assert verdict.passed
    assert verdict.has_closing_link


def test_crlf_body_masks_fenced_block_and_keeps_real_link() -> None:
    body = "Summary\r\n```\r\nCloses #9\r\n```\r\nCloses #5179\r\n"
    verdict = evaluate_pr_closes_link("feat: x", body, [], None, "pull_request")
    assert verdict.passed
    assert verdict.has_closing_link


def test_evaluate_does_not_mutate_the_labels_argument() -> None:
    labels = ["closes-waiver"]
    evaluate_pr_closes_link("feat: x", "Refs #5179", labels, None, "pull_request")
    assert labels == ["closes-waiver"]
