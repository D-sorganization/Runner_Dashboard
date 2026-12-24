"""Arm-only GitHub capability: enablePullRequestAutoMerge, never a merge (Refs #4249)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from coordination.merge_shepherd_exact_head import HeadReviewPass
from staff.review_arm.armer import ARM_MUTATION, GitHubArmer

HEAD = "a" * 40
NEW = "b" * 40
FORBIDDEN = ("mergePullRequest", "enqueuePullRequest", "mergeBranch", "/merge", "admin")


class FakeGitHub:
    """Records every request; serves one PR and its file list."""

    def __init__(
        self,
        *,
        head: str = HEAD,
        state: str = "OPEN",
        draft: bool = False,
        labels: tuple[str, ...] = (),
        body: str = "",
        removed: tuple[str, ...] = (),
        armed: bool = False,
        labels_truncated: bool = False,
        arm_result_head: str = HEAD,
        arm_error: bool = False,
        ejections: tuple[dict[str, Any], ...] = (),
        head_committed_at: str = "2026-11-14T21:35:50Z",
        commits: tuple[dict[str, Any], ...] | None = None,
        commits_unreadable: bool = False,
    ) -> None:
        self.pr = {
            "id": "PR_node",
            "number": 7,
            "headRefOid": head,
            "state": state,
            "isDraft": draft,
            "title": "fix: thing",
            "body": body,
            "labels": {"pageInfo": {"hasNextPage": labels_truncated}, "nodes": [{"name": n} for n in labels]},
            "autoMergeRequest": {"enabledAt": "x"} if armed else None,
            "commits": {"nodes": [{"commit": {"oid": head, "committedDate": head_committed_at}}]},
            "timelineItems": {"nodes": [dict(event) for event in ejections]},
        }
        self.removed = removed
        self.commits = (
            commits
            if commits is not None
            else (
                {
                    "sha": head,
                    "author": {"login": "d-sorgdeepseekagent[bot]"},
                    "commit": {
                        "message": "feat: seeded\n\nModel: deepseek-v4.1-flash",
                        "committer": {"date": head_committed_at},
                        "tree": {"sha": "e" * 40},
                    },
                    "parents": [{"sha": "0" * 40}],
                },
            )
        )
        self.commits_unreadable = commits_unreadable
        self.arm_result_head = arm_result_head
        self.arm_error = arm_error
        self.graphql_calls: list[tuple[str, dict[str, Any]]] = []
        self.rest_calls: list[str] = []

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.graphql_calls.append((query, variables))
        if query.lstrip().startswith("mutation"):
            if self.arm_error:
                raise OSError("GitHub refused")
            return {
                "enablePullRequestAutoMerge": {
                    "pullRequest": {
                        "headRefOid": self.arm_result_head,
                        "autoMergeRequest": {"enabledAt": "now", "mergeMethod": "SQUASH"},
                    }
                }
            }
        return {"repository": {"pullRequest": self.pr}}

    def rest_get(self, path: str) -> Any:
        self.rest_calls.append(path)
        if "/commits" in path:
            if self.commits_unreadable:
                return {"message": "Not Found"}
            number = int(path.rsplit("page=", 1)[1])
            rows = self.commits[(number - 1) * 100 : number * 100]
            return [dict(row) if isinstance(row, dict) else row for row in rows]
        page = int(path.rsplit("page=", 1)[1])
        files = [{"filename": f, "status": "removed"} for f in self.removed]
        files.append({"filename": "a.py", "status": "modified"})
        return files if page == 1 else []

    @property
    def mutations(self) -> list[tuple[str, dict[str, Any]]]:
        return [c for c in self.graphql_calls if c[0].lstrip().startswith("mutation")]

    def assert_never_merged(self) -> None:
        for query, _vars in self.mutations:
            assert "enablePullRequestAutoMerge" in query
            assert not any(word in query for word in FORBIDDEN)
        for path in self.rest_calls:
            assert "/merge" not in path


def _armer(gh: FakeGitHub) -> GitHubArmer:
    return GitHubArmer(graphql=gh.graphql, rest_get=gh.rest_get)


def test_arms_with_enable_auto_merge_pinned_to_head() -> None:
    gh = FakeGitHub()
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out.armed is True
    assert len(gh.mutations) == 1
    query, variables = gh.mutations[0]
    assert query == ARM_MUTATION
    assert variables == {"id": "PR_node", "oid": HEAD}
    assert "SQUASH" in query
    gh.assert_never_merged()


def test_mutation_text_is_arm_only() -> None:
    assert "enablePullRequestAutoMerge" in ARM_MUTATION
    assert "expectedHeadOid" in ARM_MUTATION
    assert not any(word in ARM_MUTATION for word in FORBIDDEN)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"head": NEW}, "head moved"),
        ({"state": "MERGED"}, "not open"),
        ({"draft": True}, "draft"),
        ({"labels": ("do-not-merge",)}, "hold_label"),
        ({"labels_truncated": True}, "labels incomplete"),
        ({"removed": ("docs/old.md",)}, "deletes 1 tracked file"),
    ],
)
def test_refusals_make_no_mutation(kwargs: dict[str, Any], reason: str) -> None:
    gh = FakeGitHub(**kwargs)
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out.armed is False
    assert reason in out.detail
    assert gh.mutations == []


def test_held_pr_is_refused() -> None:
    gh = FakeGitHub()
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset({("Tools", 7)}), review_passes=(_review_pass(HEAD),))
    assert (out.armed, out.detail) == (False, "held_pr")
    assert gh.mutations == []


def test_issue_4449_style_deletion_refused_unless_acknowledged() -> None:
    removed = ("articles/a.md", "articles/b.jsx")
    out = _armer(FakeGitHub(removed=removed)).arm(
        "AffineDrift", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),)
    )
    assert out.armed is False
    by_label = FakeGitHub(removed=removed, labels=("deletions-acknowledged",))
    out_label = _armer(by_label).arm("AffineDrift", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out_label.armed is True
    by_body = FakeGitHub(removed=removed, body="Summary\ndeletions-acknowledged: yes\n")
    out_body = _armer(by_body).arm("AffineDrift", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out_body.armed is True


def test_already_armed_is_not_rearmed() -> None:
    gh = FakeGitHub(armed=True)
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert (out.armed, out.detail) == (True, "already armed")
    assert gh.mutations == []


def test_arm_error_is_reported_not_retried_or_merged() -> None:
    gh = FakeGitHub(arm_error=True)
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out.armed is False
    assert len(gh.mutations) == 1
    gh.assert_never_merged()


def test_arm_result_at_other_head_is_not_reported_armed() -> None:
    gh = FakeGitHub(arm_result_head=NEW)
    assert _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),)).armed is False


def test_live_head_reads_pr_state() -> None:
    live = _armer(FakeGitHub(labels=("x",), draft=True)).live("Tools", 7)
    assert (live.head_sha, live.state, live.draft, live.labels) == (HEAD, "OPEN", True, ("x",))


def test_live_head_with_truncated_labels_fails_closed() -> None:
    with pytest.raises(OSError):
        _armer(FakeGitHub(labels_truncated=True)).live("Tools", 7)


def test_armer_module_has_no_merge_capability() -> None:
    import inspect

    from staff.review_arm import armer

    source = inspect.getsource(armer)
    assert "mergePullRequest" not in source
    assert "enqueuePullRequest" not in source
    assert "pulls/{pr}/merge" not in source
    assert "arm_auto_merge" not in source


# --- RD#4704: exact-head review pass required before arm ---


def _review_pass(sha: str = HEAD) -> HeadReviewPass:
    # Fresh timestamp: pass_at_head enforces a 72h TTL, so a pinned date turns this
    # suite into a time bomb (red for every test at first, CI never ran it here).
    return HeadReviewPass(
        pr=7,
        head_sha=sha,
        verdict="approve",
        recorded_at=datetime.now(tz=UTC).isoformat(),
        reviewer_model="gpt-6-luna",
    )


def test_arm_refuses_without_exact_head_review_pass() -> None:
    gh = FakeGitHub()
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=())
    assert out.armed is False
    assert "no_exact_head_pass" in out.detail
    assert gh.mutations == []


def test_arm_refuses_when_pass_older_than_ttl() -> None:
    """A pinned 72h+ old approve must not satisfy the gate (the shipped-branch defect)."""
    gh = FakeGitHub()
    old_pass = HeadReviewPass(pr=7, head_sha=HEAD, verdict="approve", recorded_at="2026-11-27T00:00:00+00:00")
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(old_pass,))
    assert out.armed is False
    assert "no_exact_head_pass" in out.detail
    assert gh.mutations == []


def test_arm_refuses_when_pass_at_wrong_head() -> None:
    gh = FakeGitHub()
    stale_pass = HeadReviewPass(
        pr=7,
        head_sha=NEW,
        verdict="approve",
        recorded_at=datetime.now(tz=UTC).isoformat(),
    )
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(stale_pass,))
    assert out.armed is False
    assert "no_exact_head_pass" in out.detail
    assert gh.mutations == []


def test_arm_requires_review_passes_argument() -> None:
    """RD#4807: no caller may arm without handing the armer the exact-head evidence."""
    gh = FakeGitHub()
    with pytest.raises(TypeError):
        _armer(gh).arm("Tools", 7, HEAD, holds=frozenset())  # type: ignore[call-arg]
    assert gh.mutations == []


def test_arm_with_none_review_passes_fails_closed() -> None:
    """RD#4807: ``None`` is not a bypass; it is refused like an empty list."""
    gh = FakeGitHub()
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=None)  # type: ignore[arg-type]
    assert (out.armed, out.detail) == (False, "no_exact_head_pass")
    assert gh.mutations == []


def test_arm_succeeds_with_exact_head_review_pass() -> None:
    gh = FakeGitHub()
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out.armed is True
    assert len(gh.mutations) == 1


# --- #5336: the hub arm route judges independence against every PR contributor ---

CLAUDE_LANE_BOT = "d-sorgclaudeagent[bot]"
CODEX_LANE_BOT = "d-sorgcodexagent[bot]"


def _commit_row(login: str, message: str) -> dict[str, Any]:
    return {
        "sha": HEAD,
        "author": {"login": login},
        "commit": {
            "message": message,
            "committer": {"date": "2026-11-14T21:35:50Z"},
            "tree": {"sha": "e" * 40},
        },
        "parents": [{"sha": "p" * 40}],
    }


def _approve_by(model: str) -> HeadReviewPass:
    return HeadReviewPass(
        pr=7,
        head_sha=HEAD,
        verdict="approve",
        recorded_at=datetime.now(tz=UTC).isoformat(),
        reviewer_model=model,
    )


def test_an_earlier_contributors_pass_cannot_arm_through_the_hub_route() -> None:
    """#5336: a later commit's trailer cannot launder an earlier contributor's PASS on this route."""
    gh = FakeGitHub(
        commits=(
            _commit_row(CLAUDE_LANE_BOT, "feat: claude slice\n\nModel: claude-opus-5-5"),
            _commit_row(CODEX_LANE_BOT, "fix: codex follow-up\n\nAgent-Id: codex"),
        )
    )
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_approve_by("claude-opus-5-5"),))
    assert out.armed is False
    assert "contributor" in out.detail
    assert gh.mutations == []


def test_a_hand_resolved_merge_with_an_ordinary_message_cannot_arm() -> None:
    """#5337: a conflict-resolved merge lacking 'Conflicts:' and a trailer is not a pure merge."""
    earlier = _commit_row(CODEX_LANE_BOT, "feat: codex\n\nAgent-Id: codex")
    earlier["sha"] = "d" * 40
    merge = {
        "sha": HEAD,
        "author": {"login": CLAUDE_LANE_BOT},
        "commit": {
            "message": "Merge branch 'main' into feature",
            "committer": {"date": "2026-11-14T21:35:50Z"},
            "tree": {"sha": "e" * 40},
        },
        "parents": [{"sha": "d" * 40}, {"sha": "c" * 40}],
    }
    gh = FakeGitHub(commits=(earlier, merge))
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_approve_by("claude-opus-5-5"),))
    assert out.armed is False
    assert "contributor" in out.detail
    assert gh.mutations == []


def test_a_non_contributors_pass_still_arms_through_the_hub_route() -> None:
    """The contributor set must not over-hold a genuine independent reviewer."""
    gh = FakeGitHub(commits=(_commit_row(CODEX_LANE_BOT, "feat: codex\n\nAgent-Id: codex"),))
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_approve_by("gemini-4-neon-high"),))
    assert out.armed is True
    assert len(gh.mutations) == 1


def test_unreadable_commit_history_refuses_the_hub_arm() -> None:
    gh = FakeGitHub(commits_unreadable=True)
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_approve_by("gemini-4-neon-high"),))
    assert out.armed is False
    assert "contributor" in out.detail
    assert gh.mutations == []


def test_a_commit_history_at_the_endpoint_cap_refuses_the_hub_arm() -> None:
    """GitHub lists at most 250 PR commits; a list that long may be partial and never arms."""
    rows = tuple(_commit_row(CODEX_LANE_BOT, f"fix: {i}\n\nAgent-Id: codex") for i in range(250))
    gh = FakeGitHub(commits=rows)
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_approve_by("gemini-4-neon-high"),))
    assert out.armed is False
    assert "unreadable" in out.detail


@pytest.mark.parametrize("count", [100, 101, 249])
def test_a_multi_page_commit_history_is_read_whole_and_arms(count: int) -> None:
    rows = tuple(_commit_row(CODEX_LANE_BOT, f"fix: {i}\n\nAgent-Id: codex") for i in range(count))
    gh = FakeGitHub(commits=rows)
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_approve_by("gemini-4-neon-high"),))
    assert out.armed is True, out.detail


GEMINI_LANE_BOT = "d-sorggeminiagent[bot]"
HUB_RELAY_BOT = "d-sorg-runner-dashboard[bot]"


def _arm_claude_then_codex_branch(review: HeadReviewPass) -> tuple[Any, FakeGitHub]:
    """Arm a branch whose first commit is Claude's and whose latest commit is Codex's."""
    gh = FakeGitHub(
        commits=(
            _commit_row(CLAUDE_LANE_BOT, "feat: claude slice\n\nModel: claude-opus-5-5"),
            _commit_row(CODEX_LANE_BOT, "fix: codex follow-up\n\nAgent-Id: codex"),
        )
    )
    return _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(review,)), gh


@pytest.mark.parametrize("model", ["", "deepseek-v4.1-flash"])
def test_a_contributors_login_cannot_arm_whatever_model_the_pass_names(model: str) -> None:
    """#5336: the App login is authenticated; an empty or foreign model id must not hide it."""
    out, gh = _arm_claude_then_codex_branch(replace(_approve_by(model), reviewer_login=CLAUDE_LANE_BOT))
    assert out.armed is False
    assert CLAUDE_LANE_BOT in out.detail
    assert "contributor lane" in out.detail
    assert gh.mutations == []


def test_a_contributors_provider_cannot_arm_behind_a_foreign_model() -> None:
    """#5336: the run store's executing provider is provenance too, so it is judged as well."""
    out, gh = _arm_claude_then_codex_branch(replace(_approve_by("deepseek-v4.1-flash"), reviewer_provider="claude"))
    assert out.armed is False
    assert "contributor lane" in out.detail
    assert gh.mutations == []


@pytest.mark.parametrize(
    ("model", "login"),
    [("", ""), ("unknown", ""), (" Unknown ", ""), ("unknown", HUB_RELAY_BOT)],
)
def test_a_pass_from_an_unidentifiable_reviewer_is_refused(model: str, login: str) -> None:
    """#5336: independence cannot be shown for a reviewer nobody can name, so the arm fails closed."""
    out, gh = _arm_claude_then_codex_branch(replace(_approve_by(model), reviewer_login=login))
    assert out.armed is False
    assert "reviewer could not be identified" in out.detail
    assert gh.mutations == []


@pytest.mark.parametrize(
    "commits",
    [
        (),
        ("bad-row",),
        ({"sha": "1" * 40, "author": "not-a-dict", "commit": "not-a-dict"},),
        ({"foo": "bar"},),
    ],
)
def test_malformed_or_empty_commit_history_refuses_the_hub_arm(commits: tuple) -> None:
    gh = FakeGitHub(commits=commits)  # type: ignore[arg-type]
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_approve_by("gemini-4-neon-high"),))
    assert out.armed is False
    assert "contributor" in out.detail
    assert gh.mutations == []


def test_commit_history_without_the_head_refuses_the_hub_arm() -> None:
    row = _commit_row(CODEX_LANE_BOT, "feat: codex\n\nAgent-Id: codex")
    row["sha"] = "c" * 40
    gh = FakeGitHub(commits=(row,))
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_approve_by("gemini-4-neon-high"),))
    assert out.armed is False
    assert "contributor" in out.detail
    assert gh.mutations == []


def test_a_pass_predating_the_head_commit_refuses_the_hub_arm() -> None:
    from datetime import timedelta

    now = datetime.now(tz=UTC)
    head_at = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    row = _commit_row(CODEX_LANE_BOT, "feat: codex\n\nAgent-Id: codex")
    row["sha"] = HEAD
    row["commit"]["committer"]["date"] = head_at
    gh = FakeGitHub(commits=(row,), head_committed_at=head_at)
    stale = replace(
        _approve_by("gemini-4-neon-high"),
        recorded_at=(now - timedelta(hours=2)).isoformat(),
    )
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(stale,))
    assert out.armed is False
    assert "predates" in out.detail
    assert gh.mutations == []


def test_a_real_ledger_pass_keeps_its_provider_and_cannot_arm_as_a_contributor(tmp_path: Path) -> None:
    from staff.review_arm.ledger import Ledger, Verdict

    ledger = Ledger(tmp_path / "ledger.db")
    ledger.ingest(
        Verdict(
            repo="Tools",
            pr=7,
            head_sha=HEAD,
            verdict="approve",
            provider="claude",
            identity="run-1",
            model="deepseek-v4.1-flash",
            summary="LGTM",
        )
    )
    passes = ledger.review_passes("Tools", 7, HEAD)
    assert passes and passes[0].reviewer_provider == "claude"
    row = _commit_row(CLAUDE_LANE_BOT, "feat: claude slice\n\nModel: claude-opus-5-5")
    row["sha"] = HEAD
    codex_row = _commit_row(CODEX_LANE_BOT, "fix: codex\n\nAgent-Id: codex")
    codex_row["sha"] = "d" * 40
    gh = FakeGitHub(commits=(row, codex_row))
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=passes)
    assert out.armed is False
    assert "contributor" in out.detail
    assert gh.mutations == []


def test_github_review_passes_carry_the_reviewer_login() -> None:
    from coordination.merge_shepherd_exact_head import collect_review_passes_from_github_reviews

    passes = collect_review_passes_from_github_reviews(
        [
            {
                "state": "APPROVED",
                "commit": {"oid": HEAD},
                "author": {"login": CLAUDE_LANE_BOT},
                "submittedAt": "2026-11-15T00:00:00Z",
                "body": (f"Independent Exact-Head Acceptance Review (`seat` / `claude-opus-5-6`)\nPASS @{HEAD}"),
            }
        ],
        pr=7,
        author_login=CODEX_LANE_BOT,
    )
    assert passes and passes[0].reviewer_login == CLAUDE_LANE_BOT


@pytest.mark.parametrize("model", ["gemini-helium", ""])
def test_an_unrelated_reviewer_login_still_arms(model: str) -> None:
    """Control: an identified non-contributor arms, by model or by its App login alone."""
    out, gh = _arm_claude_then_codex_branch(replace(_approve_by(model), reviewer_login=GEMINI_LANE_BOT))
    assert (out.armed, out.detail) == (True, "armed")
    assert len(gh.mutations) == 1


# --- #4888: changed-file paths for the observation-only playbook shadow ---


def test_file_paths_reads_every_page_and_keeps_file_rows() -> None:
    gh = FakeGitHub(removed=("docs/old.md",))
    assert _armer(gh).file_paths("Tools", 7) == ("docs/old.md", "a.py")
    assert gh.rest_calls == ["/repos/D-sorganization/Tools/pulls/7/files?per_page=100&page=1"]


def test_file_paths_fails_closed_when_a_page_is_not_a_list() -> None:
    def rest_get(_path: str) -> Any:
        return {"message": "Not Found"}

    armer = GitHubArmer(graphql=lambda _q, _v: {}, rest_get=rest_get)
    assert armer.file_paths("Tools", 7) is None


def test_file_paths_fails_closed_when_paging_never_ends() -> None:
    pages: list[str] = []

    def rest_get(path: str) -> Any:
        pages.append(path)
        return [{"filename": f"f{i}.py"} for i in range(100)]

    armer = GitHubArmer(graphql=lambda _q, _v: {}, rest_get=rest_get)
    assert armer.file_paths("Tools", 7) is None
    assert len(pages) == 30  # bounded walk; truncation is unknown, not "all"


def test_file_paths_skips_rows_without_a_filename() -> None:
    def rest_get(_path: str) -> Any:
        return [{"filename": "", "status": "modified"}, {"status": "modified"}, {"filename": "b.py"}]

    armer = GitHubArmer(graphql=lambda _q, _v: {}, rest_get=rest_get)
    assert armer.file_paths("Tools", 7) == ("b.py",)


# --- #5012: a same-head merge-queue eviction must not be re-armed ---

STOP = "ejection_cap_unchanged_head"
LATER = "2026-11-15T01:12:40Z"


def _removal(at: str = LATER, *, reason: str = "failed_checks", login: str = "github-merge-queue") -> dict[str, Any]:
    return {"createdAt": at, "reason": reason, "actor": {"login": login}}


def test_arm_refuses_a_same_head_queue_bot_ejection() -> None:
    gh = FakeGitHub(ejections=(_removal(),))
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out.armed is False
    assert STOP in out.detail
    assert gh.mutations == []


def test_arm_does_not_confuse_a_human_dequeue_with_a_bot_ejection() -> None:
    gh = FakeGitHub(ejections=(_removal(reason="manual", login="dieterolson"),))
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out.armed is True
    assert len(gh.mutations) == 1


def test_arm_refuses_a_head_recorded_in_the_shared_ledger(tmp_path: Path, monkeypatch) -> None:
    ledger = tmp_path / "arm-refusals.json"
    ledger.write_text(
        json.dumps({"refusals": [{"repo": "Tools", "pr": 7, "head_sha": HEAD, "reason": "failed_checks"}]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AUTO_ARM_REFUSALS_PATH", str(ledger))

    gh = FakeGitHub()
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out.armed is False
    assert STOP in out.detail
    assert gh.mutations == []


def test_arm_records_a_detected_ejection_for_other_armers(tmp_path: Path, monkeypatch) -> None:
    ledger = tmp_path / "arm-refusals.json"
    # The guard starts a missing ledger in its keyed shape; seed the list shape so
    # this test pins the row contents rather than the guard's storage convention.
    ledger.write_text(json.dumps({"refusals": []}), encoding="utf-8")
    monkeypatch.setenv("AUTO_ARM_REFUSALS_PATH", str(ledger))

    gh = FakeGitHub(ejections=(_removal(),))
    out = _armer(gh).arm("Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),))
    assert out.armed is False
    rows = json.loads(ledger.read_text(encoding="utf-8"))["refusals"]
    assert [(row["repo"], row["pr"], row["head_sha"]) for row in rows] == [("Tools", 7, HEAD)]
