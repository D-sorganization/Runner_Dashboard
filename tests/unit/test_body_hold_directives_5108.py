"""Explicit hold directives vs prose label mentions (#5108)."""

from __future__ import annotations

import pytest
from auto_arm_contract import body_hold_phrase


@pytest.mark.unit
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("HOLD: do-not-arm", "do-not-arm"),
        ("Status: deliberately unarmed", "deliberately unarmed"),
        ("## HOLD: do not merge", "do not merge"),
        ("**HOLD:** needs-owner", "needs-owner"),
        ("- HOLD: leave unarmed", "leave unarmed"),
        ("needs-owner sign-off required", "needs-owner"),
        ("NEEDS-OWNER: requires owner sign-off", "needs-owner"),
        ("Please do-not-arm until Dieter checks.", "do-not-arm"),
    ],
)
def test_explicit_hold_directives_refuse(body: str, expected: str) -> None:
    assert body_hold_phrase(body) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "body",
    [
        "The summary describes the CI hold-label vocabulary, including needs-owner and do-not-arm tokens.",
        "This PR was falsely refused because its prose mentioned needs-owner as an example label.",
        "Labels such as needs-owner are vocabulary here, not a directive to hold this PR.",
        "Document `needs-owner`, `do-not-arm`, and `do not merge` tokens.",
        "The false positive matched 'needs-owner' in prose describing hold labels.",
    ],
)
def test_prose_label_mentions_do_not_refuse(body: str) -> None:
    assert body_hold_phrase(body) is None
