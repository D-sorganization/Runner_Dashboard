"""Review binding must validate both heads before granting any kind of PASS (#5303)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from coordination import merge_shepherd_exact_head as shepherd
from coordination.merge_shepherd import has_deterministic_failure_or_unauthorized_requeue
from coordination.merge_shepherd_carry_forward import (
    HeadCheckFailure,
    failed_fix_passes_from_cycle,
    pass_with_carry_forward,
)
from coordination.merge_shepherd_exact_head import HeadReviewPass, head_sha_matches, pass_at_head
from staff.review import parse_review_verdict

from shared_scripts import independent_exact_head_review as guard
from staff import independent_exact_head_verdict as verdict

NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
STAMP = "2026-12-23T10:00:00Z"
HEAD = "abcdef0" + "a" * 33


@pytest.mark.parametrize("bad", ["abcdef", "not-a-sha", "abcdef0-invalid", "a" * 65, True, 1234567, None])
def test_equal_malformed_heads_never_bind_a_pass(bad: str) -> None:
    review = HeadReviewPass(1, bad, "approve", STAMP)
    assert pass_at_head([review], pr=1, head_sha=bad, now=NOW) == (False, "missing_pass_at_head")


def test_nonhex_suffix_cannot_match_a_valid_prefix() -> None:
    bad = HEAD[:7] + "-invalid"
    assert not head_sha_matches(HEAD[:7], bad)
    assert not head_sha_matches(bad, HEAD[:7])


def test_invalid_candidate_does_not_excuse_manual_dequeue() -> None:
    comment = {"body": f"VERDICT: PASS @{HEAD[:7]}\nclearing prior manual dequeue", "createdAt": STAMP}
    assert has_deterministic_failure_or_unauthorized_requeue([], [comment], head_sha=HEAD[:7] + "-bad") == (
        True,
        "manual_dequeue_without_authorization",
    )


@pytest.mark.parametrize("short,head", [("abc123", "abc123"), (HEAD[:7], HEAD + "-bad")])
def test_unvalidatable_head_still_anchors_a_deterministic_failure_hold(short: str, head: str) -> None:
    comment = {"body": f"deterministic failure on head {short} in merge_group", "createdAt": STAMP}
    assert has_deterministic_failure_or_unauthorized_requeue([], [comment], head_sha=head) == (
        True,
        "deterministic_failure_unchanged_head",
    )


def test_bad_evidence_cannot_make_a_valid_prefix_ambiguous() -> None:
    assert head_sha_matches(f" {HEAD[:7].upper()} ", HEAD, known_shas=(HEAD, HEAD[:-1] + "z"))


def test_short_pin_must_be_unique_among_long_object_ids() -> None:
    assert not head_sha_matches(HEAD[:7], HEAD[:7] + "a" * 57, known_shas=(HEAD[:7] + "b" * 57,))


def test_invalid_target_cannot_inherit_a_pass_by_diff_fingerprint() -> None:
    review = HeadReviewPass(1, HEAD, "approve", STAMP)
    assert pass_with_carry_forward(
        [review], pr=1, head_sha="invalid", head_fingerprint="same", pass_fingerprints={HEAD: "same"}, now=NOW
    ) == (False, "missing_pass_at_head")


def test_invalid_approval_cannot_reset_an_open_fix_cycle() -> None:
    failures = [
        HeadCheckFailure(1, HEAD, STAMP, "FAILURE"),
        HeadCheckFailure(1, "b" * 40, "2026-12-23T11:00:00Z", "FAILURE"),
    ]
    forged = HeadReviewPass(1, "not-a-sha", "approve", "2026-12-23T10:30:00Z")
    assert failed_fix_passes_from_cycle([forged], failures, pr=1) == 1


def test_equal_short_pins_do_not_resolve_two_distinct_full_heads() -> None:
    assert not head_sha_matches(HEAD[:7], HEAD[:7], known_shas=(HEAD, HEAD[:7] + "b" * 33))


@pytest.mark.parametrize("oid", [HEAD.upper(), HEAD[:7], "garbage", 1234567])
def test_change_request_needs_proof_of_a_different_head(oid: object) -> None:
    from coordination.merge_shepherd_pass import _only_older_head_change_requests

    request = {"state": "CHANGES_REQUESTED", "commit": {"oid": oid}}
    reviews = {"nodes": [request], "totalCount": 1, "pageInfo": {"hasNextPage": False}}
    assert not _only_older_head_change_requests({"headRefOid": HEAD, "reviews": reviews})


def test_numeric_oid_is_not_github_review_evidence() -> None:
    request = {"state": "CHANGES_REQUESTED", "commit": {"oid": 1234567}}
    assert shepherd.collect_review_passes_from_github_reviews([request], pr=1) == ()


def test_requeue_history_uses_the_same_normalized_head() -> None:
    from coordination.merge_shepherd_requeue import suppression_detail

    failure = (f" {HEAD.upper()} ", "deterministic", "pytest", STAMP)
    assert (
        suppression_detail(head_sha=HEAD, head_committed_at="", removals=(), failures=(failure, failure), comments=())
        == "deterministic_merge_group"
    )


@pytest.mark.parametrize("bad", [1234567, "not-a-sha"])
def test_invalid_quorum_head_is_a_contract_error(bad: str) -> None:
    from coordination.merge_shepherd_family_quorum import family_quorum_at_head

    with pytest.raises(ValueError, match="head_sha"):
        family_quorum_at_head([], pr=1, head_sha=bad, author_provider="claude")


@pytest.mark.parametrize("head", [HEAD + "-bad", HEAD.ljust(65, "a")])
def test_relay_cannot_expand_a_review_pin_into_a_malformed_head(head: str) -> None:
    from staff.review_arm.relay_publish import compose_relay_body
    from staff.review_arm.verdicts import RunOutcome

    outcome = RunOutcome("verdict", "approve", 0, False, HEAD[:7], "review")
    body, binding = compose_relay_body(run_id="run", head=head, text="review", outcome=outcome, reviewer_model="model")
    assert binding is None
    assert "PASS @" not in body


def test_verdict_cannot_bind_a_numeric_run_head() -> None:
    parsed = verdict.IndependentExactHeadStaffResult(verdict="PASS", pr_number=1, head_sha="1234567")
    with pytest.raises(verdict.VerdictContextMismatch):
        verdict.validate_independent_verdict_against_run(parsed, expected_pr_number=1, expected_head_sha=1234567)


@pytest.mark.parametrize("sha", [1234567, HEAD + "-bad"])
def test_lookup_rejects_invalid_github_head_before_binding(sha: object) -> None:
    from unittest.mock import Mock, patch

    response = Mock(status_code=200)
    response.json.return_value = {"head": {"sha": sha}}
    with (
        patch.object(verdict, "mint_runner_dashboard_verdict_token"),
        patch.object(verdict.httpx, "get", return_value=response),
        pytest.raises(verdict.VerdictPostError),
    ):
        verdict.fetch_pull_head_sha("Runner_Dashboard", 1)


@pytest.mark.parametrize("pin", [HEAD[:6], HEAD + "f" * 25, HEAD[:7] + "oops", HEAD + "-old", HEAD[:7] + "/other"])
@pytest.mark.parametrize(
    "template",
    [
        "Independent Exact-Head Acceptance Review\nVerdict: PASS @{pin}",
        "Verdict: APPROVED @{pin}\nHead: {head}",
        "Verdict: APPROVE.\nHead: {pin}",
    ],
)
def test_review_ingest_never_truncates_an_invalid_pin(template: str, pin: str) -> None:
    reviewer = {"login": "d-sorggeminiagent[bot]"}
    review = {"state": "APPROVED", "body": template.format(pin=pin, head=HEAD)}
    graphql = {**review, "author": reviewer, "commit": {"oid": HEAD}}
    rest = {**review, "user": reviewer, "commit_id": HEAD}
    assert not shepherd.collect_review_passes_from_github_reviews([graphql], pr=1, author_login="d-sorgcodexagent[bot]")
    assert not guard.parse_github_reviews([rest])


def test_invalid_pin_cannot_clear_manual_dequeue_or_publish_a_pass() -> None:
    pin = HEAD[:7] + "-old"
    body = f"Independent Exact-Head Acceptance Review\nVerdict: PASS @{pin}\nclearing prior manual dequeue"
    comment = {"body": body, "author": {"login": "d-sorggeminiagent[bot]"}, "createdAt": STAMP}
    assert has_deterministic_failure_or_unauthorized_requeue([], [comment], head_sha=HEAD)[0]
    assert not shepherd.collect_review_passes_from_comments([comment], pr=1, author_login="d-sorgcodexagent[bot]")
    line = f"STAFF_RESULT: independent_review PASS #1 @{pin}"
    assert verdict.parse_independent_exact_head_staff_result(line) is None
    assert not parse_review_verdict(line).head_sha
    assert not parse_review_verdict(f"STAFF_RESULT: review approve #1 @{pin}").head_sha


def test_long_review_pin_is_preserved_and_never_approves_a_different_full_id() -> None:
    long_id = HEAD + "b" * 24
    body = f"Independent Exact-Head Acceptance Review\nVerdict: PASS @{long_id}."
    parsed = guard.parse_independent_review_comment(body)
    assert parsed and parsed.head_sha == long_id
    assert not guard.head_sha_matches(parsed.head_sha, HEAD)
    review = {"state": "APPROVED", "body": body, "author": {"login": "d-sorggeminiagent[bot]"}}
    for oid in (long_id, HEAD):
        rows = shepherd.collect_review_passes_from_github_reviews(
            [{**review, "commit": {"oid": oid}}], pr=1, author_login="d-sorgcodexagent[bot]"
        )
        assert bool(rows) == (oid == long_id)


@pytest.mark.parametrize("suffix", "—(|<…-/_")
@pytest.mark.parametrize("veto", ["FIX-NEEDED", "BLOCKED"])
def test_punctuation_cannot_hide_a_later_veto(suffix: str, veto: str) -> None:
    marker = "Independent Exact-Head Acceptance Review\nVerdict: "
    author = {"login": "d-sorggeminiagent[bot]"}
    body = f"{marker}{veto} @{HEAD[:8]}{suffix}tests red"
    comments = [
        {"author": author, "createdAt": STAMP, "body": f"{marker}PASS @{HEAD}"},
        {"author": author, "createdAt": "2026-12-23T11:00:00Z", "body": body},
    ]
    rows = shepherd.collect_review_passes_from_comments(comments, pr=1, author_login="d-sorgcodexagent[bot]")
    assert pass_at_head(rows, pr=1, head_sha=HEAD, now=NOW) == (False, "rejected_at_head")
    review = {"state": "COMMENTED", "author": author, "commit": {"oid": HEAD}, "body": body}
    assert shepherd.collect_review_passes_from_github_reviews([review], pr=1)[0].verdict == "reject"
    parsed = guard.parse_independent_review_comment(body)
    assert parsed and (parsed.verdict, parsed.head_sha) == (veto, HEAD[:8])
    decision = "review changes" if veto == "BLOCKED" else "independent_review FIX-NEEDED"
    line = f"STAFF_RESULT: {decision} #1 @{HEAD[:8]}{suffix}tests red"
    assert guard.parse_staff_result_comment(line)
    assert shepherd.collect_review_passes_from_comments([{**comments[1], "body": line}], pr=1)[0].verdict == "reject"


@pytest.mark.parametrize("pin", [" " + HEAD, f"`{HEAD}`", HEAD[:6], "HEAD"])
def test_unreadable_relay_preserves_a_veto_and_distinguishes_escalation(pin: str) -> None:
    line = f"STAFF_RESULT: review changes #1 @{pin}"
    review = {"state": "COMMENTED", "body": line, "commit": {"oid": HEAD}, "submittedAt": "2026-12-23T11:00:00Z"}
    prior = HeadReviewPass(1, HEAD, "approve", STAMP)
    rows = shepherd.collect_review_passes_from_github_reviews([review], pr=1)
    assert pass_at_head([prior, *rows], pr=1, head_sha=HEAD, now=NOW) == (False, "rejected_at_head")
    assert parse_review_verdict(line.replace("changes", "escalate")).verdict == "escalate"
    assert parse_review_verdict(line.replace("changes", "approve")).verdict is None


def test_guard_preserves_six_digit_objections_without_granting_a_pass() -> None:
    marker = "Independent Exact-Head Acceptance Review\nVerdict: "
    veto = guard.parse_independent_review_comment(f"{marker}FIX-NEEDED @{HEAD[:6]}")
    assert veto and veto.head_sha == HEAD[:6]
    assert guard.parse_independent_review_comment(f"{marker}PASS @{HEAD[:6]}") is None
