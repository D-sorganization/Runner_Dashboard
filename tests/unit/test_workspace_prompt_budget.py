"""Prompt fallbacks and runtime trimming with synthetic, local-only context."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from staff.standards_registry import ContextBudgetExceededError, FleetStandards, estimate_tokens

from staff import workspace
from staff.roles import RoleSpec

pytestmark = pytest.mark.unit

_STANDARDS = FleetStandards("1.2.3", "Sample standards", "fixture", "fixture.md")


def _prompt(role: RoleSpec | None = None, /, **options: Any) -> str:
    return workspace.compose_prompt(
        role or RoleSpec("reviewer", "Reviewer"),
        repo="",
        target_ref="example",
        branch="",
        operator_prompt="Review the sample",
        lifecycle_fence="Keep the boundary",
        custom_standards=_STANDARDS,
        **options,
    )


def test_missing_or_unreadable_instructions_keep_full_standards(tmp_path: Path) -> None:
    assert _STANDARDS.body in _prompt(target_repo_path=tmp_path)
    instructions = tmp_path / "AGENTS.md"
    instructions.write_text(_STANDARDS.pin, encoding="utf-8")

    with patch.object(Path, "read_text", side_effect=OSError("fixture read failed")) as read:
        prompt = _prompt(target_repo_path=instructions)

    read.assert_called_once()
    assert _STANDARDS.body in prompt
    assert "Fleet standards pinned:" not in prompt


def test_missing_playbook_keeps_a_pointer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace, "playbook_text", lambda path: "")
    role = RoleSpec("reviewer", "Reviewer", playbook="docs/sample.md", instructions="Check the labels")

    prompt = _prompt(role)

    assert "Repository_Management/docs/sample.md" in prompt
    assert "Check the labels" in prompt
    assert prompt.endswith("Keep the boundary")


@pytest.mark.parametrize("keep", range(6))
def test_runtime_cap_drops_optional_context_in_order(keep: int) -> None:
    # Most important first. Measure the precise cap for the retained sections.
    context = {
        "lease_note": "[lease]",
        "consolidation": "[consolidation]",
        "focus": "[focus]",
        "library_references": "[references]",
        "related_context": "[related]",
    }
    retained = dict(list(context.items())[:keep])
    cap = estimate_tokens(_prompt(**retained))

    prompt = _prompt(prompt_token_cap=cap, **context)

    assert estimate_tokens(prompt) <= cap
    assert [block for block in context.values() if block in prompt] == list(retained.values())
    assert "Review the sample" in prompt
    assert prompt.endswith("Keep the boundary")


def test_runtime_cap_can_remove_lessons_without_losing_the_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHBOARD_PORT", raising=False)
    required = _prompt()
    report: dict[str, Any] = {}

    lessons = ["Sample lesson " * 30]
    cap = estimate_tokens(required)
    prompt = _prompt(lessons=lessons, prompt_token_cap=cap, trim_report=report)

    assert prompt == required
    assert _prompt(lessons=lessons, prompt_token_cap=cap) == prompt
    assert report["context_degraded"] is True
    assert report["context_trimmed"] == ["lessons"]


@pytest.mark.parametrize("cap", [0, -1])
def test_runtime_cap_must_be_positive(cap: int) -> None:
    with pytest.raises(ContextBudgetExceededError, match="must be positive"):
        _prompt(prompt_token_cap=cap)


def test_mandatory_content_is_never_silently_truncated() -> None:
    with pytest.raises(ContextBudgetExceededError, match="Prompt budget exceeded after trimming"):
        _prompt(prompt_token_cap=estimate_tokens(_prompt()) - 1)
