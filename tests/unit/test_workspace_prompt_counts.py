"""The Tier 1 counts describe the blocks that survived prompt assembly."""

from __future__ import annotations

from typing import Any

import pytest
from staff.dispatch_bundle import DispatchBundle
from staff.lessons import RepoLessonsResult
from staff.standards_registry import FleetStandards, estimate_tokens

from staff import workspace
from staff.roles import RoleSpec

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fixed_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace, "dashboard_api_note", lambda: "Fixture note.")


def _compose(
    skills: str = "", lessons: str = "", *, cap: int | None = None, report: dict[str, Any] | None = None
) -> str:
    standards = FleetStandards("1.2.3", "Sample standards.", "fixture", "fixture.md")
    bundle = DispatchBundle(
        skill_pin="sample@1.0.0",
        skill_version="1.0.0",
        standards_version=standards.version,
        standards_pin=standards.pin,
        skill_block=skills,
        standards_block=standards.body,
        standards=standards,
    )
    return workspace.compose_prompt(
        RoleSpec("reviewer", "Reviewer"),
        repo="",
        branch="",
        target_ref="example",
        operator_prompt="Review the sample",
        lifecycle_fence="Keep the boundary",
        dispatch_bundle=bundle,
        repo_lessons_result=RepoLessonsResult(lessons, (), {}, estimate_tokens(lessons)),
        prompt_token_cap=cap,
        trim_report=report,
    )


def test_runtime_trim_drops_lessons_completely() -> None:
    required = _compose()
    report: dict[str, Any] = {}
    prompt = _compose(lessons="L" * 400, cap=estimate_tokens(required), report=report)

    assert prompt == required
    assert report["context_trimmed"] == ["lessons"]
    assert report["tier1_lessons_tokens"] == report["tier1_skills_tokens"] == 0


def test_runtime_trim_counts_only_retained_lessons() -> None:
    skills, lessons = "S" * 201, "L" * 401
    required = _compose(skills)
    cap = estimate_tokens(required) + 30
    report: dict[str, Any] = {}
    prompt = _compose(skills, lessons, cap=cap, report=report)

    # The lessons sit between the unchanged skill block and the required suffix.
    prefix, suffix = required.split(skills)
    kept = prompt.removeprefix(prefix + skills + "\n\n").removesuffix(suffix)
    assert kept.startswith("L") and len(kept) < len(lessons)
    assert estimate_tokens(prompt) == cap
    assert report["context_trimmed"] == ["lessons"]
    assert report["tier1_skills_tokens"] == estimate_tokens(skills)
    assert report["tier1_lessons_tokens"] == estimate_tokens(kept)


def test_runtime_trim_after_tier1_trim_counts_final_skill_and_pin() -> None:
    skills, lessons = "S" * 3600, "L" * 1200
    required = _compose()
    prefix, suffix = required.split("\n\n", 1)
    first: dict[str, Any] = {}
    initial = _compose(skills, lessons, report=first)
    first_lessons = initial.removeprefix(prefix + "\n\n" + skills + "\n\n").removesuffix("\n\n" + suffix)
    assert first["context_trimmed"] == ["lessons"]
    assert 0 < first["tier1_lessons_tokens"] == estimate_tokens(first_lessons) < estimate_tokens(lessons)
    assert first["tier1_skills_tokens"] == estimate_tokens(skills)

    cap = estimate_tokens(required) + 150
    report: dict[str, Any] = {}
    prompt = _compose(skills, lessons, cap=cap, report=report)

    kept = prompt.removeprefix(prefix + "\n\n").removesuffix("\n\n" + suffix)
    assert kept.startswith("S") and kept.endswith("sample@1.0.0)")
    assert estimate_tokens(prompt) == cap < estimate_tokens(initial)
    assert report["context_degraded"] is True
    assert report["context_trimmed"] == ["lessons", "skills"]
    assert report["tier1_skills_tokens"] == estimate_tokens(kept)
    assert report["tier1_lessons_tokens"] == 0


def test_fitting_prompt_keeps_blocks_and_counts() -> None:
    skills, lessons = "Sample skill", "Sample lesson"
    original = _compose(skills, lessons)
    report: dict[str, Any] = {}
    assert _compose(skills, lessons, cap=estimate_tokens(original), report=report) == original
    assert report == {
        "tier1_lessons_tokens": estimate_tokens(lessons),
        "tier1_skills_tokens": estimate_tokens(skills),
    }
