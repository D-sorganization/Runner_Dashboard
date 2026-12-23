"""Tests for scripts/check_noreply_identities.py."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

import scripts.check_noreply_identities as noreply_identities
from scripts.check_noreply_identities import (
    check_range,
    load_allowlist,
    validate_noreply_email,
)

pytestmark = pytest.mark.unit

_ALLOWLIST_PATH = Path(__file__).resolve().parents[1] / "config" / "fleet_noreply_identities.json"
ALLOWLIST = load_allowlist(_ALLOWLIST_PATH)

GENERAL_EMAIL = "289268526+d-sorggeneralagent[bot]@users.noreply.github.com"
CLAUDE_EMAIL = "289268093+d-sorgclaudeagent[bot]@users.noreply.github.com"
# Merge of #4754 (bb33f51) was authored by this app and failed merge_group run 46241490487.
RUNNER_DASHBOARD_EMAIL = "275798569+d-sorg-runner-dashboard[bot]@users.noreply.github.com"
OPENBOT_EMAIL = "335604065+openbotgit[bot]@users.noreply.github.com"
UNNUMBERED_CURSOR = "d-sorgcursoragent[bot]@users.noreply.github.com"
UNNUMBERED_GEMINI = "d-sorggeminiagent[bot]@users.noreply.github.com"
UNKNOWN_EMAIL = "106227221+derHoizer@users.noreply.github.com"
MISMATCHED_CLAUDE = "289268526+d-sorgclaudeagent[bot]@users.noreply.github.com"
PUBLISHED_UNREWRITABLE = "ffa9dd720bc8e9508fb54f3177fe65fdbc5babd9"  # pragma: allowlist secret
# PR #5265 head a61dc46 used unnumbered d-sorgclaudeagent[bot] noreply; branch rules reject force-push.
PUBLISHED_UNREWRITABLE_5265 = "a61dc46254cbf8d49d625de6d2be21914741e932"  # pragma: allowlist secret


def test_allowlisted_numbered_noreply_passes() -> None:
    assert validate_noreply_email(GENERAL_EMAIL, ALLOWLIST) is None
    assert validate_noreply_email(CLAUDE_EMAIL, ALLOWLIST) is None


def test_runner_dashboard_merge_bot_passes_noreply_guard() -> None:
    """The app that writes merge commits must be allowlisted.

    main bb33f51 failed the noreply guard because its author was
    d-sorg-runner-dashboard[bot], which then failed Main CI auto-release.
    """
    assert validate_noreply_email(RUNNER_DASHBOARD_EMAIL, ALLOWLIST) is None


def test_openbot_co_author_passes_noreply_guard() -> None:
    """Co-author trailers written by the OpenBot app must not fail the guard.

    PR #4971 commit 519bef5 was rejected on this address. GitHub resolves login
    ``openbotgit[bot]`` to id 335604065 with type Bot, the same app the
    allowlist already carries under the bare ``openbotgit`` spelling.
    """
    assert validate_noreply_email(OPENBOT_EMAIL, ALLOWLIST) is None


def test_unnumbered_noreply_fails() -> None:
    for email in (UNNUMBERED_CURSOR, UNNUMBERED_GEMINI, "d-sorggeneralagent[bot]@users.noreply.github.com"):
        reason = validate_noreply_email(email, ALLOWLIST)
        assert reason is not None
        assert "must be" in reason


def test_unknown_numbered_noreply_fails() -> None:
    reason = validate_noreply_email(UNKNOWN_EMAIL, ALLOWLIST)
    assert reason is not None
    assert "106227221" in reason
    assert "allowlist" in reason


def test_mismatched_id_login_fails() -> None:
    wrong = "289268526+d-sorgclaudeagent[bot]@users.noreply.github.com"
    reason = validate_noreply_email(wrong, ALLOWLIST)
    assert reason is not None
    assert "allowlist" in reason


def test_non_noreply_is_ignored() -> None:
    assert validate_noreply_email("agent@example.com", ALLOWLIST) is None
    assert validate_noreply_email("cursoragent@cursor.com", ALLOWLIST) is None


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "tester")
    _git(path, "config", "user.email", "agent@example.com")
    _git(path, "config", "commit.gpgsign", "false")


def _commit(
    repo: Path,
    message: str,
    *,
    author_email: str,
    committer_email: str | None = None,
) -> None:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "tester"
    env["GIT_AUTHOR_EMAIL"] = author_email
    env["GIT_COMMITTER_NAME"] = "tester"
    env["GIT_COMMITTER_EMAIL"] = committer_email or author_email
    _git(repo, "commit", "-m", message, env=env)


def _rev(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _seed(repo: Path, body: str = "base") -> str:
    (repo / "f").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(repo, body, author_email="agent@example.com")
    return _rev(repo)


def _allow_file(repo: Path) -> Path:
    path = repo / "allow.json"
    path.write_text(
        json.dumps({"identities": [{"id": "289268526", "login": "d-sorggeneralagent[bot]"}]}),
        encoding="utf-8",
    )
    return path


def test_co_authored_by_trailer_is_scanned(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    allow = load_allowlist(_allow_file(repo))
    base = _seed(repo)
    (repo / "f").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(
        repo,
        f"fix\n\nCo-authored-by: gemini <{UNNUMBERED_GEMINI}>\n",
        author_email="agent@example.com",
    )
    violations = check_range(repo, base, _rev(repo), allow)
    assert len(violations) == 1
    assert violations[0].field == "Co-authored-by"
    assert violations[0].email == UNNUMBERED_GEMINI


def test_unnumbered_author_email_fails_range(tmp_path: Path) -> None:
    repo = tmp_path / "author"
    _init_repo(repo)
    allow = load_allowlist(_allow_file(repo))
    base = _seed(repo)
    (repo / "f").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(repo, "bad author", author_email=UNNUMBERED_CURSOR)
    violations = check_range(repo, base, _rev(repo), allow)
    assert len(violations) == 2
    assert {item.field for item in violations} == {"author email", "committer email"}
    assert {item.email for item in violations} == {UNNUMBERED_CURSOR}


def test_unnumbered_committer_email_fails_range(tmp_path: Path) -> None:
    repo = tmp_path / "committer"
    _init_repo(repo)
    allow = load_allowlist(_allow_file(repo))
    base = _seed(repo)
    (repo / "f").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(
        repo,
        "bad committer",
        author_email="agent@example.com",
        committer_email=UNNUMBERED_CURSOR,
    )
    violations = check_range(repo, base, _rev(repo), allow)
    assert len(violations) == 1
    assert violations[0].field == "committer email"
    assert violations[0].email == UNNUMBERED_CURSOR


def test_unknown_trailer_and_history_before_base_are_scoped(tmp_path: Path) -> None:
    """Commits at or before base are merged history and stay out of the check."""
    repo = tmp_path / "scope"
    _init_repo(repo)
    (repo / "f").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(repo, "ancient bad", author_email=UNNUMBERED_CURSOR)
    base = _rev(repo)
    (repo / "f").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(
        repo,
        f"head\n\nCo-authored-by: stranger <{UNKNOWN_EMAIL}>\n",
        author_email=GENERAL_EMAIL,
    )
    violations = check_range(repo, base, _rev(repo), ALLOWLIST)
    assert len(violations) == 1
    assert violations[0].field == "Co-authored-by"
    assert violations[0].email == UNKNOWN_EMAIL


def test_allowlisted_commit_range_passes(tmp_path: Path) -> None:
    repo = tmp_path / "ok"
    _init_repo(repo)
    base = _seed(repo)
    (repo / "f").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(
        repo,
        f"feat\n\nCo-authored-by: claude <{CLAUDE_EMAIL}>\n",
        author_email=GENERAL_EMAIL,
    )
    assert check_range(repo, base, _rev(repo), ALLOWLIST) == []


def test_published_unrewriteable_commit_is_the_4900_merge() -> None:
    """Branch rules reject force-push, so this published SHA cannot be rewritten."""
    assert noreply_identities.UNREWRITABLE_COMMITS == frozenset({PUBLISHED_UNREWRITABLE, PUBLISHED_UNREWRITABLE_5265})


def test_unrewriteable_sha_skips_only_that_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mismatched address still fails on every commit except the published SHA."""
    repo = tmp_path / "grandfather"
    _init_repo(repo)
    base = _seed(repo)
    (repo / "f").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(repo, "published mismatch", author_email=MISMATCHED_CLAUDE)
    published = _rev(repo)
    monkeypatch.setattr(noreply_identities, "UNREWRITABLE_COMMITS", frozenset({published}))
    assert check_range(repo, base, published, ALLOWLIST) == []

    (repo / "f").write_text("c\n", encoding="utf-8")
    _git(repo, "add", "f")
    _commit(repo, "later mismatch", author_email=MISMATCHED_CLAUDE)
    later = _rev(repo)
    violations = check_range(repo, base, later, ALLOWLIST)
    assert {item.commit for item in violations} == {later}
    assert {item.field for item in violations} == {"author email", "committer email"}
