"""TDD tests for the fail-closed abort barrier (#4992 / #5021).

Red phase: these tests target the *fixed* API and behaviour; they FAIL on the
current best-effort / swallowing implementation.  Green phase: they pass once
both functions are updated.

Bugs under test
---------------
(a) review._publish_review_aborted_barrier  – swallows VerdictPostError; must
    propagate it as CodeReviewerRunOutcome(status="failed", …) instead.
(b) independent_exact_head_verdict.publish_review_aborted_barrier – calls
    fetch_pull_head_sha at run time (race with stale abort barriers); must
    accept and use a bound ``head_sha`` parameter instead, and must raise
    VerdictPostError rather than swallowing failures.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Path setup – backend packages live under backend/
# ---------------------------------------------------------------------------
_BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

# ---------------------------------------------------------------------------
# Imports from the modules under test
# ---------------------------------------------------------------------------
from staff.independent_exact_head_verdict import (  # noqa: E402
    VerdictPostError,
    publish_review_aborted_barrier,
)
from staff.review import _publish_review_aborted_barrier  # noqa: E402

# ===========================================================================
# (b) independent_exact_head_verdict.publish_review_aborted_barrier
# ===========================================================================


class TestPublishReviewAbortedBarrierIndependent:
    """publish_review_aborted_barrier in independent_exact_head_verdict."""

    _COMMON = dict(
        repo="Runner_Dashboard",
        pr_number=99,
        head_sha="abc1234" * 5 + "ab",  # 42-char fake sha
        failure_class="infrastructure_error",
        error="pytest timeout",
    )

    # ------------------------------------------------------------------
    # (b1) bound head_sha – fetch_pull_head_sha must NOT be called
    # ------------------------------------------------------------------
    def test_does_not_call_fetch_pull_head_sha(self) -> None:
        """Fixed: head_sha is provided by caller; live fetch must not happen."""
        with (
            patch("staff.independent_exact_head_verdict.fetch_pull_head_sha") as mock_fetch,
            patch("staff.independent_exact_head_verdict.mint_runner_dashboard_verdict_token") as mock_mint,
            patch("staff.independent_exact_head_verdict.post_pr_comment") as mock_post,
            patch("staff.independent_exact_head_verdict.confirm_verdict_comment_published"),
        ):
            mock_mint.return_value = MagicMock(token="tok")
            mock_post.return_value = 42
            publish_review_aborted_barrier(**self._COMMON)

        mock_fetch.assert_not_called()

    # ------------------------------------------------------------------
    # (b2) fail-closed: post_pr_comment failure must raise VerdictPostError
    # ------------------------------------------------------------------
    def test_raises_on_post_pr_comment_failure(self) -> None:
        """Fixed: post failure must propagate as VerdictPostError, not return False."""
        with (
            patch("staff.independent_exact_head_verdict.fetch_pull_head_sha"),
            patch(
                "staff.independent_exact_head_verdict.mint_runner_dashboard_verdict_token",
                return_value=MagicMock(token="tok"),
            ),
            patch(
                "staff.independent_exact_head_verdict.post_pr_comment",
                side_effect=VerdictPostError("network error"),
            ),
        ):
            with pytest.raises(VerdictPostError):
                publish_review_aborted_barrier(**self._COMMON)

    # ------------------------------------------------------------------
    # (b3) fail-closed: confirm_verdict_comment_published failure must raise
    # ------------------------------------------------------------------
    def test_raises_on_confirm_failure(self) -> None:
        """Fixed: readback failure must propagate as VerdictPostError."""
        with (
            patch("staff.independent_exact_head_verdict.fetch_pull_head_sha"),
            patch(
                "staff.independent_exact_head_verdict.mint_runner_dashboard_verdict_token",
                return_value=MagicMock(token="tok"),
            ),
            patch(
                "staff.independent_exact_head_verdict.post_pr_comment",
                return_value=7,
            ),
            patch(
                "staff.independent_exact_head_verdict.confirm_verdict_comment_published",
                side_effect=VerdictPostError("readback timeout"),
            ),
        ):
            with pytest.raises(VerdictPostError):
                publish_review_aborted_barrier(**self._COMMON)

    # ------------------------------------------------------------------
    # (b4) happy path: succeeds silently (returns None, no exception)
    # ------------------------------------------------------------------
    def test_happy_path_returns_none(self) -> None:
        """Fixed: on success, function returns None (not bool)."""
        with (
            patch("staff.independent_exact_head_verdict.fetch_pull_head_sha"),
            patch(
                "staff.independent_exact_head_verdict.mint_runner_dashboard_verdict_token",
                return_value=MagicMock(token="tok"),
            ),
            patch("staff.independent_exact_head_verdict.post_pr_comment", return_value=99),
            patch("staff.independent_exact_head_verdict.confirm_verdict_comment_published"),
        ):
            result = publish_review_aborted_barrier(**self._COMMON)

        assert result is None

    # ------------------------------------------------------------------
    # (b5) pr_number=None must still be handled (no-op, no raise)
    # ------------------------------------------------------------------
    def test_none_pr_number_is_noop(self) -> None:
        """When pr_number is None, the fixed function should raise TypeError
        because the signature no longer accepts None (pr_number: int)."""
        with pytest.raises(TypeError):
            publish_review_aborted_barrier(
                repo="Runner_Dashboard",
                pr_number=None,  # type: ignore[arg-type]
                head_sha="abc123",
                failure_class="infrastructure_error",
            )


# ===========================================================================
# (a) review._publish_review_aborted_barrier
# ===========================================================================


class TestPublishReviewAbortedBarrierReview:
    """_publish_review_aborted_barrier in review.py."""

    _COMMON = dict(
        repo="Runner_Dashboard",
        pr_number=99,
        head_sha="abc1234" * 5 + "ab",
        failure_class="infrastructure_error",
        error="pytest timeout",
    )

    # ------------------------------------------------------------------
    # (a1) VerdictPostError propagates as CodeReviewerRunOutcome(failed)
    # ------------------------------------------------------------------
    def test_propagates_verdict_post_error_as_failed_outcome(self) -> None:
        """Fixed: VerdictPostError must surface as CodeReviewerRunOutcome(status='failed')."""
        with patch(
            "staff.independent_exact_head_verdict.publish_review_aborted_barrier",
            side_effect=VerdictPostError("network error"),
        ):
            outcome = _publish_review_aborted_barrier(**self._COMMON)

        assert outcome is not None
        assert outcome.status == "failed"

    # ------------------------------------------------------------------
    # (a2) failure_class is propagated into the outcome
    # ------------------------------------------------------------------
    def test_failure_class_propagated(self) -> None:
        with patch(
            "staff.independent_exact_head_verdict.publish_review_aborted_barrier",
            side_effect=VerdictPostError("boom"),
        ):
            outcome = _publish_review_aborted_barrier(**self._COMMON)

        assert outcome is not None
        assert outcome.failure_class == "infrastructure_error"

    # ------------------------------------------------------------------
    # (a3) success: returns None when barrier is posted without error
    # ------------------------------------------------------------------
    def test_success_returns_none(self) -> None:
        """Fixed: when publish_review_aborted_barrier succeeds, returns None."""
        with patch("staff.independent_exact_head_verdict.publish_review_aborted_barrier", return_value=None):
            outcome = _publish_review_aborted_barrier(**self._COMMON)

        assert outcome is None

    # ------------------------------------------------------------------
    # (a4) pr_number=None: skip barrier, return None
    # ------------------------------------------------------------------
    def test_none_pr_number_returns_none(self) -> None:
        """When pr_number is None, no barrier is attempted and None is returned."""
        with patch("staff.independent_exact_head_verdict.publish_review_aborted_barrier") as mock_pub:
            outcome = _publish_review_aborted_barrier(
                repo="Runner_Dashboard",
                pr_number=None,
                head_sha=None,
                failure_class="infrastructure_error",
                error="",
            )

        mock_pub.assert_not_called()
        assert outcome is None

    # ------------------------------------------------------------------
    # (a5) head_sha is passed through to the inner call
    # ------------------------------------------------------------------
    def test_head_sha_passed_to_inner(self) -> None:
        """Fixed: head_sha must be forwarded to publish_review_aborted_barrier."""
        with patch("staff.independent_exact_head_verdict.publish_review_aborted_barrier") as mock_pub:
            _publish_review_aborted_barrier(**self._COMMON)

        call_kwargs = mock_pub.call_args.kwargs
        assert call_kwargs.get("head_sha") == self._COMMON["head_sha"]

    # ------------------------------------------------------------------
    # (a6) missing head_sha with pr_number set must fail closed
    # ------------------------------------------------------------------
    @pytest.mark.parametrize("bad_sha", [None, "", "   "])
    def test_missing_head_sha_with_pr_fails_closed(self, bad_sha: str | None) -> None:
        """Fail closed when pr_number is known but bound head_sha is absent."""
        with patch("staff.independent_exact_head_verdict.publish_review_aborted_barrier") as mock_pub:
            outcome = _publish_review_aborted_barrier(
                repo="Runner_Dashboard",
                pr_number=99,
                head_sha=bad_sha,
                failure_class="submodule_init",
                error="aborted",
            )

        mock_pub.assert_not_called()
        assert outcome is not None
        assert outcome.status == "failed"
        assert outcome.retryable is False
        assert outcome.failure_class == "submodule_init"


class TestBoundHeadShaDispatchWiring:
    """Dispatch and post-classification wiring for bound head_sha (#5021)."""

    def test_runner_ops_forwards_bound_head_sha_to_finalizer(self) -> None:
        from types import SimpleNamespace

        from staff import runner_ops

        rec = SimpleNamespace(
            id="run-1",
            role="code-reviewer",
            repo="Runner_Dashboard",
            prompt="Review PR #99",
            target_kind="pr",
            target_ref="PR #99",
            pr_number=99,
            head_sha="b" * 40,
        )
        plan = SimpleNamespace(repo="Runner_Dashboard", model="gpt-5", provider="codex", head_sha="a" * 40)
        with patch(
            "staff.review.maybe_finalize_code_reviewer_run",
            return_value=("failed", "provider_error", False, "", ""),
        ) as fin:
            runner_ops.apply_code_reviewer_post_classification(
                MagicMock(),
                rec,  # type: ignore[arg-type]
                plan,  # type: ignore[arg-type]
                1,
                "failed",
                "provider_error",
                True,
                "err",
                "rem",
                "",
                Path("/tmp/t.log"),
            )
        assert fin.call_args.kwargs["head_sha"] == "a" * 40

    def test_prepare_review_params_binds_head_sha_from_probe(self) -> None:
        from staff.review import prepare_review_params

        probe = MagicMock()
        probe.pr_author_trailers.return_value = []
        probe.get_pull_head_sha.return_value = "c" * 40
        params = prepare_review_params(
            {"repo": "Runner_Dashboard", "pr": 99, "provider": "codex"},
            gh_probe=probe,
        )
        assert params["head_sha"] == "c" * 40
