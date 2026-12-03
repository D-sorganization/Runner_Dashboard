"""RD #4821: a PR that already merged must not make the merge shepherd's disarm fail.

Two defects combine in :func:`scripts.automerge_guard.read_merge_disposition`, the read that
decides whether a planned disarm still has anything to clear.

**The timeline read never ran.** ``_gh_lines`` prepends only ``gh``, so the caller has to name the
subcommand, and every other caller in the file does (``_commit_shas``, ``_deletion_reasons``). This
one passed the bare path, so the CLI answered

    unknown command "repos/D-sorganization/Runner_Dashboard/issues/4812/timeline?per_page=100" for "gh"

and the ``except RuntimeError`` turned that into ``in_mq = True``. Measured live on 2026-12-01 with
the fleet App identity: for #4812, #4813 and #4815 the corrected read returns
``[added_to_merge_queue, removed_from_merge_queue]`` — none of them queued — while
``read_merge_disposition()`` reported ``MergeDisposition(auto_merge_on=False, in_merge_queue=True)``
for all three. So ``disposition_cleared`` was false for every PR: the ``already_clear`` no-op that
#4251 added could never fire, ``disarm_for_shepherd``'s ``after`` read could never read clear, and
every executed disarm reported ``disarmed=False``/``exit_code=1``, which ``merge_shepherd_pass.py``
turns into a red main. The unit fakes matched on the path and ignored ``argv[1]``, which is why CI
stayed green on a call that cannot work.

**A merged PR still looked queued.** GitHub leaves ``added_to_merge_queue`` in the timeline after
the queue merges a PR, so even the corrected read reports a queue entry that no longer exists and
that nothing can remove. ``_revalidate_disarm`` re-plans, the PR is no longer ``OPEN`` so
``plan_repo_disarms`` yields nothing, and ``disarm_for_shepherd`` raises ``disarm revalidation
failed`` — permanent red for work that already landed.

Fail-closed is kept: a PR GitHub will not describe still yields ``(True, True)``, and an open PR
whose newest queue event is ``added_to_merge_queue`` still reads as not cleared.
"""

from __future__ import annotations

import importlib
import sys
from functools import partial
from typing import Any

import pytest

import scripts.merge_shepherd_pass as msp
from scripts import automerge_guard
from tests.unit.test_automerge_guard_disarm_route_4251 import LiveGitHubGh
from tests.unit.test_merge_shepherd_disarm_executor_4618 import _completed

RD = "D-sorganization/Runner_Dashboard"
HEAD = "a" * 40


def _guard_module() -> Any:
    """The module object ``_disarm_via_guard`` actually imports.

    ``scripts/merge_shepherd_pass.py`` puts ``scripts/`` on ``sys.path`` and imports
    ``automerge_guard`` bare, which is a second module object beside ``scripts.automerge_guard``;
    patching only one leaves the executor talking to the real GitHub.
    """
    scripts_dir = str(msp.Path(__file__).resolve().parents[2] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    return importlib.import_module("automerge_guard")


class _NotHeld:
    """Stand-in ``HoldVerdict`` for a PR under no hold."""

    held = False

    @staticmethod
    def describe() -> str:
        return ""


def _patch_guard(monkeypatch: pytest.MonkeyPatch, fake: Any) -> None:
    """Route the executor's guard calls through ``fake`` and leave the guard logic itself live."""
    guard_mod = _guard_module()
    for module in (automerge_guard, guard_mod):
        monkeypatch.setattr(module, "check_token_identity", lambda **_kw: True)
        monkeypatch.setattr(module, "evaluate_hold", lambda *_a, **_kw: _NotHeld())
        monkeypatch.setattr(module, "read_merge_disposition", partial(guard_mod.read_merge_disposition, runner=fake))
        monkeypatch.setattr(module, "disarm_for_shepherd", partial(guard_mod.disarm_for_shepherd, runner=fake))


def _revalidation_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove the no-op path runs first: the heavy revalidation GraphQL is never allowed to."""

    def _boom(**_kw: object) -> bool:
        raise OSError("gh: HTTP 502")

    monkeypatch.setattr(msp, "_revalidate_disarm", _boom)


#: Top-level subcommands the installed CLI lists in its own usage block (measured 2026-12-01).
#: A REST path is not one of them, so ``gh repos/...`` fails before it reaches GitHub.
GH_TOP_LEVEL = frozenset(
    "alias api attestation auth browse cache codespace co completion config extension gist "
    "gpg-key issue label org pr preview project release repo ruleset run search secret "
    "ssh-key status variable workflow".split()
)


class GhContractGh(LiveGitHubGh):
    """``LiveGitHubGh`` plus the two behaviours CI never modelled: argv validation and PR state."""

    def __init__(
        self,
        *,
        state: str = "open",
        queue_events: tuple[str, ...] = ("added_to_merge_queue", "removed_from_merge_queue"),
        **kw: Any,
    ) -> None:
        super().__init__(**kw)
        self.state = state
        self.queue_events = queue_events
        self.timeline_calls = 0
        self.pull_read_fails = False

    def __call__(self, cmd: Any) -> Any:
        argv = list(cmd)
        joined = " ".join(argv)
        self.calls.append(argv)
        if len(argv) < 2 or argv[1] not in GH_TOP_LEVEL:
            return _completed(returncode=1, stderr=f'unknown command "{argv[1]}" for "gh"')
        if self.pull_read_fails and "--jq" in argv and "pulls" in joined:
            return _completed(returncode=1, stderr="gh: HTTP 502")
        if "--jq" in argv and "@tsv" in joined and ".auto_merge != null" in joined:
            return _completed(stdout=f"{self.state}\t{str(self.auto_merge_on).lower()}\n")
        if "/timeline" in joined:
            self.timeline_calls += 1
            return _completed(stdout="".join(f"{event}\n" for event in self.queue_events))
        return super().__call__(argv)


def test_repo_path_reads_use_the_api_subcommand() -> None:
    """Every REST read must be ``gh api <path>``, or the CLI rejects it before GitHub sees it."""
    fake = GhContractGh(auto_merge_on=False)
    automerge_guard.read_merge_disposition(RD, 4812, runner=fake)
    malformed = [call for call in fake.calls if call[1] not in GH_TOP_LEVEL]
    assert not malformed, f"gh would reject these: {malformed}"


def test_open_pr_removed_from_the_queue_reads_cleared() -> None:
    """#4813 and #4815 at 2026-12-01: not armed, and the newest queue event is a removal."""
    fake = GhContractGh(auto_merge_on=False)
    disposition = automerge_guard.read_merge_disposition(RD, 4813, runner=fake)
    assert disposition == automerge_guard.MergeDisposition(auto_merge_on=False, in_merge_queue=False)
    assert automerge_guard.disposition_cleared(disposition)


def test_merged_pr_reports_nothing_left_to_clear() -> None:
    """#4812 merged at 01:10:37Z; its ``added_to_merge_queue`` event survives, its queue entry does not."""
    fake = GhContractGh(state="closed", auto_merge_on=False)
    disposition = automerge_guard.read_merge_disposition(RD, 4812, runner=fake)
    assert automerge_guard.disposition_cleared(disposition), f"a merged PR still reads as pending: {disposition}"
    assert fake.timeline_calls == 0, "a closed PR cannot merge again, so its queue history is not consulted"


def test_open_pr_still_queued_is_not_cleared() -> None:
    """The fix must not invent a clear: a live queue entry still blocks the no-op path."""
    fake = GhContractGh(auto_merge_on=False, queue_events=("added_to_merge_queue",))
    disposition = automerge_guard.read_merge_disposition(RD, 4813, runner=fake)
    assert disposition.in_merge_queue is True
    assert not automerge_guard.disposition_cleared(disposition)


def test_armed_and_queued_open_pr_is_not_cleared() -> None:
    fake = GhContractGh(auto_merge_on=True, queue_events=("added_to_merge_queue",))
    disposition = automerge_guard.read_merge_disposition(RD, 4813, runner=fake)
    assert disposition == automerge_guard.MergeDisposition(auto_merge_on=True, in_merge_queue=True)


def test_unreadable_pull_still_fails_closed() -> None:
    """No answer from GitHub is never read as "nothing to do"."""
    fake = GhContractGh(auto_merge_on=True)
    fake.pull_read_fails = True
    disposition = automerge_guard.read_merge_disposition(RD, 4813, runner=fake)
    assert disposition == automerge_guard.MergeDisposition(auto_merge_on=True, in_merge_queue=True)


def test_unrecognised_pull_answer_is_not_read_as_landed() -> None:
    """A state GitHub never reports stays fail-closed; only a real "closed" clears the plan."""
    fake = GhContractGh(state="merged", auto_merge_on=True)
    disposition = automerge_guard.read_merge_disposition(RD, 4813, runner=fake)
    assert disposition == automerge_guard.MergeDisposition(auto_merge_on=True, in_merge_queue=True)


def test_disarming_a_merged_pr_is_a_verified_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The race: the plan saw an open armed PR, and the queue merged it before the disarm ran."""
    fake = GhContractGh(state="closed", auto_merge_on=False)
    _patch_guard(monkeypatch, fake)
    _revalidation_fails(monkeypatch)

    result = msp._disarm_via_guard(RD, 4812, repo_root=msp.Path.cwd(), head_sha=HEAD, detail="rejected_at_head")

    assert result["disarmed"] is True, f"a landed PR reported as a failed disarm: {result}"
    assert result["exit_code"] == 0
    assert result.get("already_clear") is True
    assert not fake.comments, "a PR that already merged must not collect a disarm audit comment"
    assert not [call for call in fake.calls if "--disable-auto" in call or "DELETE" in call]
