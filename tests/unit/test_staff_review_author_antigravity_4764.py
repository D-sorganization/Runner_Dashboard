"""Antigravity author provenance: ``ag/`` branch prefix and per-provider App login (Refs #4764)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from staff.review import detect_author_provider, prepare_review_params, select_reviewer_provider
from staff.role_provider_chains import infer_author_provider_from_branch

pytestmark = pytest.mark.unit


class _Store:
    """Run-store stub; ``detect_author_provider`` only needs ``list_runs``."""

    def __init__(self, runs: list[Any]) -> None:
        self.runs = runs

    def list_runs(self, limit: int = 0) -> list[Any]:
        return list(self.runs)


class _Trailers:
    def __init__(self, messages: list[str]) -> None:
        self.messages = messages

    def get_commit_messages(self, repo: str, pr_number: int) -> list[str]:
        return list(self.messages)


def _run(provider: str, *, pr_number: int = 16032, branch: str = "") -> Any:
    return SimpleNamespace(
        repo="UpstreamDrift",
        role="backlog-completion",
        pr_number=pr_number,
        branch=branch,
        provider=provider,
    )


def _roster(*providers: str) -> dict[str, Any]:
    return {"code-reviewer": SimpleNamespace(providers=tuple(providers))}


@pytest.mark.parametrize(
    ("branch", "provider"),
    [
        ("ag/15693-ledger-slice5", "antigravity"),
        ("ag-15693-ledger-slice5", "antigravity"),
        ("AG/15671-legacy-spec-inventory", "antigravity"),
        ("agy/15289-slug", "antigravity"),
        ("gemini/15289-slug", "antigravity"),
    ],
)
def test_antigravity_desktop_branch_prefixes_resolve_the_author(branch: str, provider: str) -> None:
    assert infer_author_provider_from_branch(branch) == provider


@pytest.mark.parametrize("branch", ["agent/keep-open", "aggregate/notes", "aggregator/x", "a/1-x", "qwen/x", ""])
def test_unrelated_branch_prefixes_are_not_read_as_antigravity(branch: str) -> None:
    assert infer_author_provider_from_branch(branch) != "antigravity"


@pytest.mark.parametrize(
    ("login", "provider"),
    [
        ("d-sorggeminiagent[bot]", "antigravity"),
        ("D-SorgGeminiAgent[bot]", "antigravity"),
        ("d-sorgagyagent[bot]", "antigravity"),
        ("d-sorgclaudeagent[bot]", "claude"),
    ],
)
def test_single_provider_app_logins_resolve_the_author(login: str, provider: str) -> None:
    assert detect_author_provider("UpstreamDrift", 16032, author_login=login) == provider


@pytest.mark.parametrize(
    "login",
    [
        "d-sorgcodexagent[bot]",
        "d-sorggeneralagent[bot]",
        "d-sorg-runner-dashboard[bot]",
        "d-sorgdeepseekagent[bot]",
        "d-sorgcursoragent[bot]",
        "dieterolson",
        "external-contributor",
        "",
    ],
)
def test_shared_or_unknown_logins_stay_fail_closed(login: str) -> None:
    """A login that names more than one provider must never resolve an author on its own."""
    assert detect_author_provider("UpstreamDrift", 16032, author_login=login) is None


def test_bot_login_falls_back_to_the_branch_prefix() -> None:
    assert (
        detect_author_provider(
            "UpstreamDrift",
            16007,
            branch="ag/15693-ledger-slice5",
            author_login="d-sorgcodexagent[bot]",
        )
        == "antigravity"
    )


def test_run_store_record_outranks_the_bot_login() -> None:
    store = _Store([_run("codex")])
    assert detect_author_provider("UpstreamDrift", 16032, store=store, author_login="d-sorggeminiagent[bot]") == "codex"


def test_commit_trailer_outranks_the_bot_login() -> None:
    probe = _Trailers(["chore(specs): inventory\n\nAgent-Id: claude"])
    assert detect_author_provider("UpstreamDrift", 16032, gh_probe=probe, author_login="d-sorggeminiagent[bot]") == (
        "claude"
    )


def test_authenticated_login_outranks_a_conflicting_branch_name() -> None:
    assert (
        detect_author_provider(
            "UpstreamDrift",
            16032,
            branch="codex/carried-over-name",
            author_login="d-sorggeminiagent[bot]",
        )
        == "antigravity"
    )


def test_antigravity_author_gets_a_cross_family_reviewer() -> None:
    sel = select_reviewer_provider("antigravity", ["codex", "claude", "antigravity"])
    assert sel.provider in {"codex", "claude"}
    assert not sel.same_provider


def test_antigravity_author_with_only_google_providers_is_tagged_same_provider() -> None:
    sel = select_reviewer_provider("antigravity", ["antigravity", "gemini"])
    assert sel.same_provider


def test_prepare_review_params_routes_an_ag_desktop_pr_away_from_google() -> None:
    params = prepare_review_params(
        {"repo": "UpstreamDrift", "pr": 16032, "author_login": "d-sorggeminiagent[bot]"},
        roster=_roster("codex", "claude", "antigravity"),
        store=_Store([]),
        gh_probe=_Trailers([]),
    )
    assert params["provider"] in {"codex", "claude"}
