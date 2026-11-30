"""Grok author attribution: ``grok/`` branch prefix and ``grok-4.7-*`` ids (RD#4784).

Duet Barb's Nov 15-29 audit could not separate Grok lanes from Cursor/Codex.
The lane contract: a branch starting ``grok-`` or ``grok/`` names a Grok
author, and ``Agent-Id``/run-store tokens such as ``grok-4.7-high`` collapse
onto the ``grok`` key so review-arm measures the ``xai`` family separately.
"""

from __future__ import annotations

import pytest
from staff.review import (
    PROVIDER_FAMILY,
    canonical_author_provider,
    detect_author_provider,
    select_reviewer_provider,
)
from staff.role_provider_chains import infer_author_provider_from_branch

pytestmark = pytest.mark.unit


class _Trailers:
    def __init__(self, messages: list[str]) -> None:
        self.messages = list(messages)

    def get_commit_messages(self, repo: str, pr_number: int) -> list[str]:
        return self.messages


@pytest.mark.parametrize(
    ("branch", "provider"),
    [
        ("grok/4784-attribution", "grok"),
        ("grok-4.7-high-lane/queue-hygiene", "grok"),
        ("GROK/16100-mixed-case", "grok"),
    ],
)
def test_grok_lane_branch_prefixes_resolve_the_author(branch: str, provider: str) -> None:
    assert infer_author_provider_from_branch(branch) == provider


@pytest.mark.parametrize("branch", ["grokery/notes", "fix-grok-1", "my-grok/x", ""])
def test_unrelated_branch_prefixes_are_not_read_as_grok(branch: str) -> None:
    assert infer_author_provider_from_branch(branch) != "grok"


@pytest.mark.parametrize(
    ("token", "provider"),
    [
        ("grok", "grok"),
        ("grok-4.7-high", "grok"),
        ("grok/4.7", "grok"),
        ("GROK-4.7-xfast", "grok"),
    ],
)
def test_grok_model_ids_collapse_onto_the_family_key(token: str, provider: str) -> None:
    """A lane that records ``Agent-Id: grok-4.7-high`` must not become unknown_author."""
    assert canonical_author_provider(token) == provider


def test_non_lane_grok_tokens_stay_untouched() -> None:
    assert canonical_author_provider("grokery") == "grokery"


def test_grok_family_is_xai_and_measured_apart_from_cursor_and_codex() -> None:
    assert PROVIDER_FAMILY[canonical_author_provider("grok-4.7-high")] == "xai"


def test_detect_author_provider_reads_the_grok_branch() -> None:
    assert detect_author_provider("Runner_Dashboard", 1, branch="grok/4784-attribution") == "grok"


def test_detect_author_provider_reads_a_grok_commit_trailer() -> None:
    probe = _Trailers(["fix(queue): log dequeue reasons\n\nAgent-Id: grok-4.7-high"])
    assert detect_author_provider("Runner_Dashboard", 1, gh_probe=probe) == "grok"


def test_grok_author_gets_a_cross_family_reviewer() -> None:
    sel = select_reviewer_provider("grok", ["codex", "claude", "cursor-agent"])
    assert sel.provider in {"codex", "claude", "cursor-agent"}
    assert not sel.same_provider


def test_grok_author_with_only_xai_providers_is_tagged_same_provider() -> None:
    sel = select_reviewer_provider("grok", ["grok"])
    assert sel.same_provider
