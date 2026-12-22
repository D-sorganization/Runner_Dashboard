"""Regression tests for anti-phantom Rule 3 path extraction (#2123)."""

from __future__ import annotations

from pathlib import Path

from scripts.phantom_guard_issue_paths import issue_body_repo_paths

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "issues" / "2123-weekly-summary-body.md"
_VERIFY_ISSUE_ACTION = (
    Path(__file__).resolve().parents[1] / ".github" / "actions" / "verify-issue-resolution" / "action.yml"
)


def test_issue_2123_body_does_not_yield_http_route_as_repo_path() -> None:
    body = _FIXTURE.read_text(encoding="utf-8")
    assert issue_body_repo_paths(body) == []


def test_verify_issue_resolution_action_uses_shared_extractor() -> None:
    text = _VERIFY_ISSUE_ACTION.read_text(encoding="utf-8")
    assert "phantom_guard_issue_paths.py" in text
    assert "grep -oE '(backend|frontend/src|src|tests|rust_core|api)/" not in text


def test_backend_paths_are_still_detected() -> None:
    body = "Touch `backend/delivery_metrics/weekly_summary.py` and tests/unit/test_x.py."
    assert issue_body_repo_paths(body) == [
        "backend/delivery_metrics/weekly_summary.py",
        "tests/unit/test_x.py",
    ]


def test_change_fragment_paths_are_repo_paths() -> None:
    """Issue #4393 cites changes/*.md fragments. Rule 3 must see those files."""
    body = (
        "validate change fragments: "
        "`changes/4249-merge-shepherd-exact-head-pass-eligibili.md` "
        "and mypy `backend/routers/activity.py:160`."
    )
    assert issue_body_repo_paths(body) == [
        "backend/routers/activity.py",
        "changes/4249-merge-shepherd-exact-head-pass-eligibili.md",
    ]


def test_shared_scripts_and_scripts_paths_are_repo_paths() -> None:
    """#4804: Rule 3 could not see the directories the fleet's guard code actually ships from.

    ``shared_scripts/independent_exact_head_review.py`` is imported by ``scripts/automerge_guard.py``
    and packaged into the deploy artifact, yet neither prefix was in the vocabulary, so the PR
    implementing that very issue failed Rule 3 while touching exactly the file the issue named.
    """
    body = (
        "Expand `TRUSTED_INDEPENDENT_REVIEWER_LOGINS` in "
        "`shared_scripts/independent_exact_head_review.py`, the gate in scripts/automerge_guard.py "
        "and the tests/ wording stays prose."
    )
    assert issue_body_repo_paths(body) == [
        "scripts/automerge_guard.py",
        "shared_scripts/independent_exact_head_review.py",
    ]


def test_prose_slash_pairs_are_not_repo_paths() -> None:
    """#4777: the two live sentences from issue #3506 that made Rule 3 fail a docs PR.

    "tests/gates" and "tests/source" are English slash-pairs, not paths — neither
    exists in the repository, so no PR could ever satisfy Rule 3 against them.
    """
    body = (
        "verify relevant read/auth boundaries through tests/source.\n"
        "Fable's stronger concern must have explicit tests/gates, "
        "not be treated as dissent waived by consensus."
    )
    assert issue_body_repo_paths(body) == []


def test_sibling_repo_paths_are_not_local_repo_paths() -> None:
    """#5116: `Repository_Management/src/...` is a sibling repo path, not a local `src/` file."""
    body = (
        "`FleetRoutineGate.cs` "
        "(`Repository_Management/src/tools/fleet-routine-gate/src/FleetRoutineGate.cs`) "
        "maps any `WebException` `ProtocolError` (HTTP 403) to `web ProtocolError`."
    )
    assert issue_body_repo_paths(body) == []


def test_config_paths_are_repo_paths() -> None:
    """#5116: the issue names ``config/agent_principals.yml``; config/ was not in the vocabulary."""
    body = (
        "- Add `openbot-willie` to `config/agent_principals.yml` with `fleet.read` scopes. "
        "(`Repository_Management/src/tools/fleet-routine-gate/src/FleetRoutineGate.cs`)"
    )
    assert issue_body_repo_paths(body) == ["config/agent_principals.yml"]


def test_extensionless_code_span_path_is_a_repo_path() -> None:
    """#5212: ``backend/staff/wrappers/gh`` has no extension, so Rule 3 dropped it.

    The wrapper ships as an extensionless executable, which made Rule 3 unsatisfiable for
    any PR touching it: the issue names the file, the PR changes the file, and the extractor
    returned nothing to compare against the PR's file list.
    """
    body = "The wrapper `backend/staff/wrappers/gh` must refuse an empty path."
    assert issue_body_repo_paths(body) == ["backend/staff/wrappers/gh"]


def test_extensionless_tokens_outside_a_code_span_stay_out() -> None:
    """#5212: depth alone is not proof — the author must mark the token as code.

    A bare word, a single-segment slash-pair, a URL route literal and an unquoted mention of
    the same nested path are all prose; only the fenced reference counts.
    """
    body = (
        "A bare `gh` and `main` are words; `tests/gates` is a slash-pair;\n"
        "`/backend/api/v1/metrics/weekly-summary` is a URL route;\n"
        "and an unquoted mention of backend/staff/wrappers/gh is prose.\n"
        "The code span `backend/staff/gh_wip_gate_guard.py` still counts."
    )
    assert issue_body_repo_paths(body) == ["backend/staff/gh_wip_gate_guard.py"]


def test_unmatched_backtick_run_does_not_quote_a_path() -> None:
    """#5214 review: a stray backtick must not turn unquoted prose into a quoted path.

    Opening and closing backtick runs of different lengths were treated as one span, so
    the span opened by the stray backtick swallowed ``backend/a/b`` and containment
    counted it as quoted. Quoting is exact span equality, so nothing is extracted here.
    """
    body = "press the ` key, edit backend/a/b, then run `x`"
    assert issue_body_repo_paths(body) == []


def test_path_inside_a_longer_code_span_is_not_quoted() -> None:
    """#5214 review: quoting is exact-span equality, not containment.

    ```ls backend/a/b``` and ```GET /api backend/a/b``` mention the path only as part of a
    longer command span; the author did not quote the path itself, so it stays prose.
    """
    assert issue_body_repo_paths("`ls backend/a/b`") == []
    assert issue_body_repo_paths("`GET /api backend/a/b`") == []


def test_local_src_path_still_detected() -> None:
    assert issue_body_repo_paths("see `src/tools/fleet_routine_gate.py`") == ["src/tools/fleet_routine_gate.py"]


def test_real_paths_survive_beside_prose_slash_pairs() -> None:
    """The filter is precision-only: file paths and explicit directories still count."""
    body = (
        "bind tests/unit/test_obsidian_ro1_contract_truthfulness.py to the code; "
        "the tests/gates wording is prose, files under backend/routers/ stay a reference."
    )
    assert issue_body_repo_paths(body) == [
        "backend/routers/",
        "tests/unit/test_obsidian_ro1_contract_truthfulness.py",
    ]


def _rule3_matches(ref_paths: list[str], pr_files: list[str]) -> bool:
    """Mirrors the guard's comparison (``echo "$PR_FILES" | grep -qF "$path"``)."""
    return any(path in filename for path in ref_paths for filename in pr_files)


def test_quoted_extensionless_path_is_a_repo_path() -> None:
    """#5210: ``backend/staff/wrappers/gh`` is an extensionless executable, not prose.

    The wrapper has no dot in its last segment, so the file-extension test alone made
    Rule 3 blind to the one path the issue named and the PR actually changed.
    """
    body = (
        "`backend/staff/wrappers/gh` imports four names from `gh_app_credential`.\n"
        "The shared install at `~/.claude/fleet-gh/gh_app_credential.py` is older, and\n"
        "`deploy/fleet-gh/gh_app_credential.py` in Runner_Dashboard is the newer generation."
    )
    assert issue_body_repo_paths(body) == ["backend/staff/wrappers/gh"]


def test_bare_words_are_never_repo_paths() -> None:
    assert issue_body_repo_paths("Use `gh` on `main`, not `origin/main`; edit `scripts`.") == []


def test_quoted_root_with_single_segment_stays_prose() -> None:
    assert issue_body_repo_paths("add explicit `tests/gates` for the boundary") == []


def test_quoted_route_literal_is_not_a_repo_path() -> None:
    assert issue_body_repo_paths("`/backend/api/v1/metrics/weekly-summary` returns rollups.") == []


def test_rule3_matches_a_pr_touching_the_quoted_wrapper_path() -> None:
    body = "`backend/staff/wrappers/gh` imports the stale module; `backend/staff/gh_wip_gate_guard.py` stays unchanged."
    pr_files = [
        "backend/staff/wrappers/gh",
        "changes/5210-staff-gh-wrapper-names-fleet-gh-lib-vers.md",
        "tests/unit/test_staff_gh_wrapper_fleet_gh_version_5210.py",
    ]
    assert _rule3_matches(issue_body_repo_paths(body), pr_files)


def test_rule3_fails_when_the_issue_only_names_untouched_files() -> None:
    body = "Fix `backend/routers/activity.py` and `config/agent_principals.yml`."
    pr_files = [
        "changes/5210-staff-gh-wrapper-names-fleet-gh-lib-vers.md",
        "tests/unit/test_staff_gh_wrapper_fleet_gh_version_5210.py",
    ]
    assert not _rule3_matches(issue_body_repo_paths(body), pr_files)


def test_rule3_fails_on_an_unquoted_extensionless_mention() -> None:
    """Precision control: only the quoted form counts, so an unquoted mention cannot rescue a PR."""
    body = (
        "Refactor backend/staff/wrappers/gh so it fails closed; `backend/staff/gh_wip_gate_guard.py` stays unchanged."
    )
    assert issue_body_repo_paths(body) == ["backend/staff/gh_wip_gate_guard.py"]
    assert not _rule3_matches(issue_body_repo_paths(body), ["backend/staff/wrappers/gh"])
