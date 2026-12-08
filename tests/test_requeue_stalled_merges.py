"""Hermetic tests for scripts/requeue_stalled_merges.py (#2018, #4994). No network."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_SPEC = importlib.util.spec_from_file_location("requeue_stalled_merges", _SCRIPTS / "requeue_stalled_merges.py")
assert _SPEC and _SPEC.loader
requeue = importlib.util.module_from_spec(_SPEC)
sys.modules["requeue_stalled_merges"] = requeue
_SPEC.loader.exec_module(requeue)

pytestmark = pytest.mark.unit


def _done(stdout: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr="boom" if rc else "")


HEAD_1 = "a" * 40  # pragma: allowlist secret
HEAD_2 = "b" * 40  # pragma: allowlist secret
ARRIVED = "2026-12-07T08:00:00Z"
EJECTED_AT = "2026-12-07T09:00:00Z"
BOT = "github-merge-queue[bot]"
HUMAN = "dieterolson"

QueueRow = tuple[str, str, str, str]


class FakeGh:
    """Replays every ``gh`` read the scanner and the guard make for a PR."""

    def __init__(
        self,
        armed: Sequence[int],
        *,
        states: dict[int, str] | None = None,
        heads: dict[int, str] | None = None,
        queue_rows: dict[int, Sequence[QueueRow]] | None = None,
        comments: dict[int, Sequence[dict[str, object]]] | None = None,
        arrival: str = ARRIVED,
        list_rc: int = 0,
    ) -> None:
        self.armed = list(armed)
        self.states = states or {}
        self.heads = heads or {}
        self.queue_rows = queue_rows or {}
        self.comments = comments or {}
        self.arrival = arrival
        self.list_rc = list_rc
        self.calls: list[list[str]] = []

    def __call__(self, cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(cmd)
        self.calls.append(argv)
        joined = " ".join(argv)
        if "pulls?state=open" in joined:
            return _done("\n".join(map(str, self.armed)), self.list_rc)
        if "/timeline" in joined and "head_ref_force_pushed" in joined:
            return _done("")
        if "/timeline" in joined and "\\t" in joined:
            pr = int(joined.split("/issues/")[1].split("/")[0])
            return _done("\n".join("\t".join(row) for row in self.queue_rows.get(pr, ())))
        if "/timeline" in joined:
            return _done("")
        if "/check-suites" in joined:
            return _done(self.arrival)
        if "/issues/" in joined and "/comments" in joined:
            pr = int(joined.split("/issues/")[1].split("/")[0])
            return _done(json.dumps(self.comments.get(pr, [])))
        if "/pulls/" in joined and ".mergeable_state, .head.sha" in joined:
            pr = int(joined.split("/pulls/")[1].split()[0])
            return _done(f"{self.states.get(pr, 'clean')}\n{self.heads.get(pr, HEAD_1)}")
        if "/pulls/" in joined:
            pr = int(joined.split("/pulls/")[1].split()[0])
            return _done(self.states.get(pr, "clean"))
        raise AssertionError(f"unexpected gh call: {joined}")


def _row(at: str, event: str, reason: str, actor: str) -> QueueRow:
    return (at, event, reason, actor)


@pytest.fixture(autouse=True)
def _no_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts with no persisted ledger unless it asks for one."""
    monkeypatch.delenv("AUTO_ARM_REFUSALS_PATH", raising=False)


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "arm-refusals.json"
    monkeypatch.setenv("AUTO_ARM_REFUSALS_PATH", str(path))
    return path


BOT_EJECTION: QueueRow = (EJECTED_AT, "removed_from_merge_queue", "failed_checks", BOT)


def test_a_bot_ejection_of_the_unchanged_head_blocks_and_records(ledger: Path) -> None:
    """#4994: the scanner must not re-queue the head the queue just rejected."""
    gh = FakeGh([5], queue_rows={5: [_row(ARRIVED, "added_to_merge_queue", "", BOT), BOT_EJECTION]})
    enq = Enqueuer()
    report = requeue.requeue_stalled("o/r", run=gh, enqueue=enq)
    assert enq.seen == []
    assert report.stalled == ()
    payload = json.loads(ledger.read_text(encoding="utf-8"))
    assert payload[f"o/r#5@{HEAD_1[:12]}"]["ejected_at"] == EJECTED_AT


def test_a_recorded_ejection_blocks_without_any_live_timeline(ledger: Path) -> None:
    """A caller whose timeline read fails still sees the persisted refusal."""
    ledger.write_text(
        json.dumps(
            {
                f"o/r#5@{HEAD_1[:12]}": {
                    "repo": "o/r",
                    "pr": 5,
                    "head_sha": HEAD_1,
                    "reason": "failed_checks",
                    "ejected_at": EJECTED_AT,
                    "recorded_at": EJECTED_AT,
                }
            }
        ),
        encoding="utf-8",
    )
    enq = Enqueuer()
    report = requeue.requeue_stalled("o/r", run=FakeGh([5]), enqueue=enq)
    assert enq.seen == []
    assert report.stalled == ()


def test_dry_run_blocks_but_does_not_write_the_ledger(ledger: Path) -> None:
    gh = FakeGh([5], queue_rows={5: [BOT_EJECTION]})
    report = requeue.requeue_stalled("o/r", run=gh, enqueue=Enqueuer(), dry_run=True)
    assert report.stalled == ()
    assert not ledger.exists()


def test_a_new_head_after_the_ejection_is_enqueued(ledger: Path) -> None:
    """A pushed fix changes the head, so the old ejection stops applying."""
    ledger.write_text(
        json.dumps({f"o/r#5@{HEAD_1[:12]}": {"repo": "o/r", "pr": 5, "head_sha": HEAD_1, "reason": "failed_checks"}}),
        encoding="utf-8",
    )
    gh = FakeGh(
        [5],
        heads={5: HEAD_2},
        arrival="2026-12-07T09:30:00Z",
        queue_rows={5: [BOT_EJECTION]},
    )
    enq = Enqueuer()
    report = requeue.requeue_stalled("o/r", run=gh, enqueue=enq)
    assert enq.seen == [5]
    assert report.enqueued == (5,)


class Enqueuer:
    def __init__(self, fail: Sequence[int] = ()) -> None:
        self.fail = set(fail)
        self.seen: list[int] = []

    def __call__(self, repo: str, pr: int) -> tuple[bool, str]:
        assert repo == "o/r"
        self.seen.append(pr)
        return (pr not in self.fail, "boom" if pr in self.fail else "enqueued")


def test_only_clean_armed_unqueued_prs_are_enqueued() -> None:
    gh = FakeGh(
        [1, 2, 3, 4],
        states={2: "blocked", 3: "clean", 4: "unknown"},
        queue_rows={3: [_row(ARRIVED, "added_to_merge_queue", "", BOT)]},
    )
    enq = Enqueuer()
    report = requeue.requeue_stalled("o/r", run=gh, enqueue=enq)
    assert enq.seen == [1]
    assert report.enqueued == (1,)
    assert report.failed == ()


def test_a_human_dequeue_still_counts_as_unqueued() -> None:
    """#4994 counts only the bot's ejections; a manual dequeue is a person's call."""
    gh = FakeGh(
        [5],
        queue_rows={
            5: [
                _row(ARRIVED, "added_to_merge_queue", "", HUMAN),
                _row(EJECTED_AT, "removed_from_merge_queue", "dequeued", HUMAN),
            ]
        },
    )
    enq = Enqueuer()
    requeue.requeue_stalled("o/r", run=gh, enqueue=enq)
    assert enq.seen == [5]


class _SuppressingEnqueuer:
    """Enqueuer that answers the way automerge_guard does after the #4678 gate."""

    def __init__(self) -> None:
        self.seen: list[int] = []

    def __call__(self, repo: str, pr: int) -> tuple[bool, str]:
        self.seen.append(pr)
        return False, "re-queue suppressed (#4678): manual_dequeue_without_authorization on unchanged head"


def test_a_guard_suppressed_pr_is_reported_suppressed_not_failed() -> None:
    """#4784: the re-queue scan must converge — a suppression is an expected outcome, not red."""
    gh = FakeGh([5])
    enq = _SuppressingEnqueuer()
    report = requeue.requeue_stalled("o/r", run=gh, enqueue=enq)
    assert enq.seen == [5]
    assert report.suppressed == (5,)
    assert report.enqueued == ()
    assert report.failed == ()
    assert requeue.exit_code(report) == 0


def test_the_open_list_is_one_rest_call_filtering_drafts_and_unarmed() -> None:
    gh = FakeGh([])
    requeue.requeue_stalled("o/r", run=gh, enqueue=Enqueuer())
    assert len(gh.calls) == 1
    call = " ".join(gh.calls[0])
    assert "graphql" not in call
    assert "select(.draft | not)" in call and "select(.auto_merge != null)" in call


def test_dry_run_reports_but_never_enqueues() -> None:
    gh = FakeGh([1, 2])
    enq = Enqueuer()
    report = requeue.requeue_stalled("o/r", run=gh, enqueue=enq, dry_run=True)
    assert enq.seen == []
    assert report.stalled == (1, 2)
    assert report.enqueued == ()


def test_at_most_limit_prs_are_enqueued_per_run() -> None:
    gh = FakeGh(list(range(1, 20)))
    enq = Enqueuer()
    report = requeue.requeue_stalled("o/r", run=gh, enqueue=enq, limit=3)
    assert enq.seen == [1, 2, 3]
    assert report.skipped_over_limit == 16


def test_a_failed_enqueue_is_reported_and_the_rest_still_run() -> None:
    gh = FakeGh([1, 2, 3])
    enq = Enqueuer(fail=[2])
    report = requeue.requeue_stalled("o/r", run=gh, enqueue=enq)
    assert enq.seen == [1, 2, 3]
    assert report.enqueued == (1, 3)
    assert report.failed == (2,)


def test_limit_and_repo_are_validated() -> None:
    with pytest.raises(ValueError):
        requeue.requeue_stalled("o/r", run=FakeGh([]), enqueue=Enqueuer(), limit=0)
    with pytest.raises(ValueError):
        requeue.requeue_stalled("not-a-slug", run=FakeGh([]), enqueue=Enqueuer())


def test_exit_code_is_nonzero_when_listing_or_an_enqueue_fails() -> None:
    ok = requeue.RequeueReport(stalled=(1,), enqueued=(1,), failed=())
    bad = requeue.RequeueReport(stalled=(1,), enqueued=(), failed=(1,))
    assert requeue.exit_code(ok) == 0
    assert requeue.exit_code(bad) == 1
    with pytest.raises(RuntimeError):
        requeue.requeue_stalled("o/r", run=FakeGh([], list_rc=1), enqueue=Enqueuer())


@pytest.mark.parametrize(
    "detail",
    [
        "PR is clean (enqueue failed: Pull request is already queued to merge)",
        "enqueue failed: This pull request is already in the merge queue",
    ],
)
def test_losing_the_race_to_githubs_own_enqueue_counts_as_success(detail: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub may enqueue the PR between the scan and our call; that is success."""

    class Result:
        armed = False

    result = Result()
    result.detail = detail  # type: ignore[attr-defined]
    monkeypatch.setattr(requeue.automerge_guard, "enqueue_stalled_pr", lambda repo, pr: result)
    assert requeue._guard_enqueue("o/r", 7) == (True, f"already queued: {detail}")


def test_a_real_enqueue_failure_is_still_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Result:
        armed = False
        detail = "enqueue failed: Resource not accessible by integration"

    monkeypatch.setattr(requeue.automerge_guard, "enqueue_stalled_pr", lambda repo, pr: Result())
    ok, _ = requeue._guard_enqueue("o/r", 7)
    assert ok is False


def test_importing_the_module_leaves_sys_path_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lasting ``scripts/`` entry on sys.path shadows same-named top-level
    packages for every later import in the process: UpstreamDrift's
    ``scripts/motion_capture`` hid ``src/motion_capture`` (UD#11577)."""
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(_SCRIPTS)])
    before = list(sys.path)
    spec = importlib.util.spec_from_file_location("_requeue_probe", _SPEC.origin)
    assert spec and spec.loader
    probe = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "_requeue_probe", probe)
    spec.loader.exec_module(probe)
    assert sys.path == before


def test_vendored_scripts_avoid_consumer_placeholder_patterns() -> None:
    """AffineDrift's pattern_checker rejects lines that look like template
    placeholders, and it scans every .py file. A sys.path line naming the
    script directory tripped it (AffineDrift#4980), so neither vendored file
    may contain those word pairs. The pattern is assembled from pieces so this
    test file passes the same checker."""
    import re

    words = ("ins" + "ert", "yo" + "ur")
    placeholder = re.compile("|".join(f"{w}.*he" + "re" for w in words), re.IGNORECASE)
    for name in ("requeue_stalled_merges.py", "automerge_guard.py"):
        for lineno, line in enumerate((_SCRIPTS / name).read_text(encoding="utf-8").splitlines(), 1):
            assert not placeholder.search(line), f"{name}:{lineno}: {line.strip()}"
