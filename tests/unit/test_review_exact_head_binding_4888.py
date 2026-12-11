"""Exact-head SHA binding guardrail for defect-only review prompts (#4888).

A review prompt that names no usable head (empty, a branch name, or a
too-short ambiguous prefix) cannot bind its verdict to the revision it
judged, so every prompt builder must fail closed instead of rendering
an unbound ``head_sha:`` line (#4251 exact-head rule).
"""

from __future__ import annotations

import pytest
from staff.review import (
    DEFECT_ONLY_REVIEW_POLICY,
    build_exact_head_review_prompt,
    build_re_review_prompt,
    build_review_prompt,
)

pytestmark = pytest.mark.unit

_BUILDERS = (build_review_prompt, build_exact_head_review_prompt, build_re_review_prompt)
_FULL_SHA = "0123456789abcdef0123456789abcdef01234567"  # pragma: allowlist secret
_DIFF = "--- a/backend/x.py\n+++ b/backend/x.py\n-old\n+new\n"


@pytest.mark.parametrize("builder", _BUILDERS)
@pytest.mark.parametrize(
    "bad_head_sha",
    ["", "   ", "abc123", "main", "not-a-sha!", "g" * 40, "b" * 65],
)
def test_prompt_builders_reject_unbindable_head_sha(builder, bad_head_sha: str) -> None:
    with pytest.raises(ValueError, match="head_sha"):
        builder(pr=4888, repo="Runner_Dashboard", head_sha=bad_head_sha, diff=_DIFF, file_paths=("backend/x.py",))


@pytest.mark.parametrize("builder", _BUILDERS)
@pytest.mark.parametrize("head_sha", [_FULL_SHA, _FULL_SHA[:7], _FULL_SHA[:40]])
def test_prompt_builders_bind_valid_head_sha(builder, head_sha: str) -> None:
    prompt = builder(pr=4888, repo="Runner_Dashboard", head_sha=head_sha, diff=_DIFF, file_paths=("backend/x.py",))
    assert DEFECT_ONLY_REVIEW_POLICY in prompt.system
    assert f"head_sha: {head_sha}" in prompt.user
    assert head_sha not in prompt.system


def test_prompt_builders_normalize_case_and_whitespace_of_head_sha() -> None:
    prompt = build_exact_head_review_prompt(
        pr=4888,
        repo="Runner_Dashboard",
        head_sha=f"  {_FULL_SHA.upper()}  ",
        diff=_DIFF,
        file_paths=("backend/x.py",),
    )
    assert f"head_sha: {_FULL_SHA}" in prompt.user
    assert _FULL_SHA.upper() not in prompt.user
