"""Disabled-provider and author-family exclusions in mid-run failover and completion (#5051).

Follow-up to #5029: launch substitution already excluded the PR author, but the
mid-run failover loop, the cooldown substitution branch, the last-ditch chain
fallbacks and the completion same-provider flag did not.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from staff.failover_dispatch import (
    resolve_provider_and_model,
    select_provider_from_chain,
    try_chain_failover,
)
from staff.plan import RunRequest
from staff.provider_cooldown import reset_provider_cooldowns
from staff.provider_failover_config import reset_failover_config_cache
from staff.store import RunRecord, RunStore

from staff.roles import RoleSpec

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_caches() -> None:
    reset_provider_cooldowns()
    reset_failover_config_cache()


def _adapter(provider: str) -> MagicMock:
    return MagicMock(
        provider_id=provider,
        installed=lambda: True,
        unattended=True,
        default_model=f"{provider}-model",
        models=(),
        build_command=lambda *args, **kwargs: [provider],
    )


def _role(providers: tuple[str, ...], *, code_read_only: bool = False) -> RoleSpec:
    return RoleSpec(
        name="code-reviewer" if code_read_only else "worker",
        title="Worker",
        providers=providers,
        permissions={"code_read_only": True} if code_read_only else {},
    )


def _runner(store: RunStore, role: RoleSpec) -> MagicMock:
    runner = MagicMock(store=store, machine="test")
    runner._adapters = {provider: _adapter(provider) for provider in role.providers}
    return runner


def _guard() -> MagicMock:
    guard = MagicMock()
    guard.can_run.return_value = (True, "")
    return guard


def _plan() -> MagicMock:
    return MagicMock(
        role="worker",
        provider="codex",
        model="codex-model",
        repo="Runner_Dashboard",
        target_kind="pr",
        target_ref="PR #5051",
        operator_prompt="",
        prompt="do work",
        branch="staff/worker-task",
        lease_ritual=False,
        consolidation=None,
        focus="",
        head_ref="claude/lane-branch",
        strategy_mode="",
    )


def _failed_root(store: RunStore) -> None:
    store.create_run(
        RunRecord(
            id="run-root",
            role="worker",
            provider="codex",
            model="codex-model",
            machine="test",
            repo="Runner_Dashboard",
            target_kind="pr",
            target_ref="PR #5051",
            pr_number=5051,
            prompt="do work",
            status="failed",
            failure_class="provider_capacity",
            attempt=1,
            max_attempts=2,
        )
    )


def test_mid_run_failover_skips_pr_author_family(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import failover_dispatch, review

    store = RunStore(path=tmp_path / "runs.sqlite3")
    _failed_root(store)
    role = _role(("codex", "claude", "antigravity"), code_read_only=True)
    runner = _runner(store, role)
    monkeypatch.setattr(failover_dispatch, "provider_in_cooldown", lambda provider: False)
    monkeypatch.setattr(failover_dispatch, "_provider_auth_blocks", lambda provider, machine: False)
    monkeypatch.setattr(review, "detect_author_provider", lambda *args, **kwargs: "claude")

    latest = store.get_run("run-root")
    assert latest is not None
    assert try_chain_failover(runner, latest, _plan(), role, _guard(), retries_exhausted=False) is True

    scheduled = store.get_run("run-root-a2")
    assert scheduled is not None
    assert scheduled.provider == "antigravity"


def test_cooldown_substitution_skips_pr_author_family(monkeypatch: pytest.MonkeyPatch) -> None:
    import provider_switch

    from staff import failover_dispatch, review

    role = _role(("codex", "claude", "antigravity"), code_read_only=True)
    adapters = {provider: _adapter(provider) for provider in role.providers}
    monkeypatch.setattr(failover_dispatch, "_provider_auth_blocks", lambda provider, machine: False)
    monkeypatch.setattr(failover_dispatch, "provider_in_cooldown", lambda provider: provider == "codex")
    monkeypatch.setattr(failover_dispatch.quota_mod, "ceiling_percent", lambda value: None)
    monkeypatch.setattr(failover_dispatch.quota_mod, "headroom", lambda provider, ceiling: (True, ""))
    monkeypatch.setattr(provider_switch, "is_disabled", lambda provider: False)
    monkeypatch.setattr(review, "detect_author_provider", lambda *args, **kwargs: "claude")

    pick = resolve_provider_and_model(
        adapters,
        "hub",
        RunRequest(
            role="code-reviewer",
            provider="codex",
            pr=5051,
            repo="Runner_Dashboard",
            head_ref="claude/lane-branch",
            prompt="review",
        ),
        role,
    )
    assert pick.provider == "antigravity"


def test_select_chain_last_ditch_respects_author_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import failover_dispatch

    role = _role(("claude", "codex"), code_read_only=True)
    adapters = {provider: _adapter(provider) for provider in role.providers}
    monkeypatch.setattr(failover_dispatch, "_provider_auth_blocks", lambda provider, machine: False)

    with pytest.raises(ValueError, match="no provider available"):
        select_provider_from_chain(
            adapters,
            role,
            req=None,
            requested_provider=None,
            ceiling=None,
            quota_headroom=lambda provider, ceiling: True,
            skip_providers=frozenset({"claude", "codex"}),
        )


def test_select_chain_last_ditch_fallback_never_returns_disabled_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import provider_switch

    from staff import failover_dispatch, role_provider_chains

    role = _role(("claude",), code_read_only=True)
    adapters = {"claude": _adapter("claude")}
    monkeypatch.setattr(failover_dispatch, "_provider_auth_blocks", lambda provider, machine: False)
    monkeypatch.setattr(provider_switch, "is_disabled", lambda provider: True)
    # Force the empty-chain branch that falls back to ``role.providers[0]``.
    monkeypatch.setattr(role_provider_chains, "filter_chain_for_repo", lambda chain, repo: ())

    with pytest.raises(ValueError, match="no provider available"):
        select_provider_from_chain(
            adapters,
            role,
            req=None,
            requested_provider=None,
            ceiling=None,
            quota_headroom=lambda provider, ceiling: True,
        )


def test_same_provider_recomputed_from_completing_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import review

    monkeypatch.setattr(review, "detect_author_provider", lambda *args, **kwargs: "claude")

    # The selection-time tag says same-provider, but the failover attempt ran on codex.
    assert (
        review.same_provider_at_completion(
            provider="codex",
            repo="Runner_Dashboard",
            pr_number=5051,
            branch="claude/lane-branch",
            prompt=f"review {review.SAME_PROVIDER_TAG}",
        )
        is False
    )
    # No tag, but the completing attempt landed in the author's vendor family.
    assert (
        review.same_provider_at_completion(
            provider="anthropic-api",
            repo="Runner_Dashboard",
            pr_number=5051,
            branch="claude/lane-branch",
            prompt="review",
        )
        is True
    )


def test_same_provider_keeps_selection_tag_when_author_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import review

    monkeypatch.setattr(review, "detect_author_provider", lambda *args, **kwargs: None)

    assert (
        review.same_provider_at_completion(
            provider="codex",
            repo="Runner_Dashboard",
            pr_number=5051,
            branch="",
            prompt=f"review {review.SAME_PROVIDER_TAG}",
        )
        is True
    )


def test_post_classification_uses_completing_provider_for_same_provider_flag(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from staff import review, runner_ops

    captured: dict[str, object] = {}
    monkeypatch.setattr(review, "detect_author_provider", lambda *args, **kwargs: "claude")
    monkeypatch.setattr(
        review,
        "maybe_finalize_code_reviewer_run",
        lambda **kwargs: captured.update(kwargs) or ("succeeded", "", False, "", ""),
    )
    rec = RunRecord(
        id="run-review",
        role="code-reviewer",
        provider="codex",
        model="gpt-6.1-sol",
        machine="test",
        repo="Runner_Dashboard",
        target_kind="pr",
        target_ref="PR #5051",
        pr_number=5051,
        prompt=f"review {review.SAME_PROVIDER_TAG}",
        branch="claude/lane-branch",
        status="running",
    )
    plan = MagicMock(provider="codex", model="gpt-6.1-sol", repo="Runner_Dashboard", head_ref="claude/lane-branch")

    runner_ops.apply_code_reviewer_post_classification(
        store=MagicMock(),
        rec=rec,
        plan=plan,
        rc=0,
        status="succeeded",
        failure_class="",
        retryable=False,
        error="",
        remediation="",
        result_line="",
        transcript=tmp_path / "transcript.log",
    )
    assert captured["same_provider"] is False
