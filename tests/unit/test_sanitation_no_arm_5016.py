"""Sanitation dispatches must never auto-arm on PR creation (#5016)."""

from __future__ import annotations

from typing import Any

import pytest
from staff.lifecycle_fence import FENCED_LIFECYCLE
from staff.plan import RunRequest
from staff.runner_planning import build_run_plan

from staff.roles import RoleSpec


@pytest.mark.unit
def test_sanitation_dispatch_enforces_no_arm_when_restrictions_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    role = RoleSpec(
        name="sanitation",
        title="Sanitation Engineer",
        providers=("claude",),
        repos=("Gasification_Model",),
        permissions={"push_branch": True, "open_pr": True},
    )
    roles = {"sanitation": role}

    class _StubAdapter:
        unattended = True

        def installed(self) -> bool:
            return True

    adapters: dict[str, Any] = {"claude": _StubAdapter()}

    def _fake_bundle(*_a: Any, **_k: Any) -> Any:
        class _B:
            skill_pin = ""
            standards_version = ""
            standards_block = ""
            standards_tokens = 0
            lessons_block = ""

            def context_stamp(self, **_: Any) -> dict[str, str]:
                return {}

        return _B()

    monkeypatch.setattr("staff.dispatch_bundle.resolve_dispatch_bundle", _fake_bundle)
    monkeypatch.setattr("library.dispatch_hook.library_references_for_plan", lambda *_a, **_k: ("", []))
    monkeypatch.setattr(
        "staff.lessons.select_repo_lessons",
        lambda *_a, **_k: type("L", (), {"tokens": 0, "injected_ids": (), "skipped_ids": ()})(),
    )
    monkeypatch.setattr("staff.consolidation.prompt_paragraph", lambda *_a, **_k: "")
    monkeypatch.setattr("staff.focus.load_items", lambda *_a, **_k: [])
    monkeypatch.setattr("staff.focus.focus_paragraph", lambda *_a, **_k: "")
    monkeypatch.setattr(
        "staff.workspace.compose_prompt",
        lambda *_a, **k: f"body\n\n{k.get('lifecycle_fence', '')}".strip(),
    )
    monkeypatch.setattr("staff.provider_failover_config.resolve_failover_chain", lambda *_a, **_k: ())
    from staff.failover_dispatch import ProviderPick

    monkeypatch.setattr(
        "staff.failover_dispatch.resolve_provider_and_model",
        lambda *_a, **_k: ProviderPick("claude", None, "", []),
    )
    monkeypatch.setattr(
        "staff.failover_model.resolve_launch_model",
        lambda *_a, **_k: ("claude-opus-5-5", "primary"),
    )
    monkeypatch.setattr(
        "staff.cloud_dispatch.resolve_plan_execution",
        lambda *_a, **_k: ("headless", ["claude"], None, True),
    )

    plan = build_run_plan(
        RunRequest(
            role="sanitation",
            repo="Gasification_Model",
            prompt="Sweep docs IA",
            pr_lifecycle="arm_and_exit",
            pr_restrictions=(),
        ),
        roles=roles,
        adapters=adapters,
        machine="DeskComputer",
        focus_loader=lambda: [],
    )
    assert plan.pr_lifecycle == FENCED_LIFECYCLE
    assert "no_arm" in plan.pr_restrictions
    assert "OPERATOR PR BOUNDARY" in plan.prompt
    assert "do not arm auto-merge" in plan.prompt
