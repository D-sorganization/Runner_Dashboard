"""Box-state import, verdict recovery and the armd-parity arm gate (Refs #4249)."""

from __future__ import annotations

from pathlib import Path

import pytest
from staff.review_arm.ledger import Ledger, Verdict
from staff.review_arm.policy import HELD_PRS, LiveHead, arm_gate
from staff.review_arm.processor import SUMMARY_LIMIT
from staff.review_arm.verdicts import count_blocking, extract_outcome

HEAD = "a" * 40
NEW = "b" * 40

HOLDS = """\
# lifted 11-12 07:58 (r2 resolved) Tools 6030 # audit note
Gasification_Model 5873 # audit: may label nonconverged reactor run successful
not-a-number x
Tools_Private 2230 # standing hold
"""
BLOCKED = f"""\
Runner_Dashboard 4332 20126532 seed run-a560f4f95582
Runner_Dashboard 42 {HEAD[:8]} 2026-11-13T09:00 run-x blocking=2
bad line
"""
OVERRIDE = "Repository_Management 2890 0bece07e  # Dieter t1737: override placeholder-job block\n"


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "ledger.sqlite")


def test_box_state_import_is_one_time_and_persisted(ledger: Ledger, tmp_path: Path) -> None:
    counts = ledger.import_box_state(holds=HOLDS, blocked=BLOCKED, overrides=OVERRIDE)
    assert counts == {"holds": 2, "blocked": 2, "overrides": 1}
    again = ledger.import_box_state(holds=HOLDS + "Tools 1\n", blocked=BLOCKED, overrides=OVERRIDE)
    assert again == {"skipped": 1}
    reopened = Ledger(tmp_path / "ledger.sqlite")
    assert reopened.holds() == frozenset({("Gasification_Model", 5873), ("Tools_Private", 2230)})


def test_commented_hold_lines_are_not_holds(ledger: Ledger) -> None:
    ledger.import_box_state(holds=HOLDS, blocked="", overrides="")
    assert ("Tools", 6030) not in ledger.holds()


def test_imported_blocked_head_matches_by_prefix_like_the_box(ledger: Ledger) -> None:
    ledger.import_box_state(holds="", blocked=BLOCKED, overrides="")
    assert ledger.is_blocked("Runner_Dashboard", 42, HEAD)
    assert not ledger.is_blocked("Runner_Dashboard", 42, NEW)
    assert ledger.is_blocked("Runner_Dashboard", 4332, "20126532" + "c" * 32)


def test_imported_override_clears_a_blocked_head(ledger: Ledger) -> None:
    sha = "0bece07e" + "d" * 32
    ledger.import_box_state(holds="", blocked=f"Repository_Management 2890 {sha} why\n", overrides=OVERRIDE)
    assert not ledger.is_blocked("Repository_Management", 2890, sha)


def test_blocking_verdict_marks_head_blocked(ledger: Ledger) -> None:
    ledger.mark_blocked("Tools", 7, HEAD, why="run-1 blocking=1")
    assert ledger.is_blocked("Tools", 7, HEAD)
    assert not ledger.is_blocked("Tools", 7, NEW)
    assert ledger.state("Tools", 7, HEAD) == (True, False)


def test_dispatch_rounds_and_pending_runs(ledger: Ledger) -> None:
    ledger.record_dispatch("Tools", 7, HEAD, run_id="run-1", round_no=1, provider="claude")
    ledger.record_dispatch("Tools", 7, NEW, run_id="run-2", round_no=2, provider="codex")
    assert ledger.rounds("Tools", 7) == 2
    assert [d["run_id"] for d in ledger.pending_dispatches()] == ["run-1", "run-2"]
    ledger.mark_handled("run-1", outcome="approve")
    assert [d["run_id"] for d in ledger.pending_dispatches()] == ["run-2"]
    assert ledger.dispatched_at("Tools", 7, NEW)
    assert not ledger.dispatched_at("Tools", 8, NEW)


def test_escalation_is_deduplicated_per_head_and_reason(ledger: Ledger) -> None:
    assert ledger.record_escalation("Tools", 7, HEAD, "round_cap") is True
    assert ledger.record_escalation("Tools", 7, HEAD, "round_cap") is False
    assert ledger.record_escalation("Tools", 7, NEW, "round_cap") is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("No [BLOCKING] findings.\n- [NONBLOCKING] nit a.py:3", 0),
        ("- [BLOCKING] SQL injection a.py:9\n- [BLOCKING] b.py:2", 2),
        ("There are no BLOCKING findings.", 0),
        ("**[BLOCKING]** race in x.py:10", 1),
        ("zero [BLOCKING] issues; one [NONBLOCKING]", 0),
        ("", 0),
    ],
)
def test_count_blocking_is_negation_safe(text: str, expected: int) -> None:
    assert count_blocking(text) == expected


def _events(*texts: str) -> list[dict[str, object]]:
    return [{"seq": i, "kind": "result", "text": t} for i, t in enumerate(texts, 1)]


def test_outcome_pending_while_run_active() -> None:
    assert extract_outcome("queued", "", []).kind == "pending"
    assert extract_outcome("running", "", []).kind == "pending"


def test_outcome_from_succeeded_run() -> None:
    events = _events("ok a.py:1\nSTAFF_RESULT: review approve #7")
    out = extract_outcome("succeeded", "review approve #7 @aaaaaaa", events)
    assert (out.kind, out.verdict, out.recovered, out.verdict_head) == ("verdict", "approve", False, "aaaaaaa")
    assert out.text.startswith("ok a.py:1")


def test_outcome_recovered_from_events_after_failed_post_step() -> None:
    text = "Looks right x.py:4\nSTAFF_RESULT: review approve #7 @aaaaaaa"
    out = extract_outcome("failed", "", _events("thinking", text))
    assert (out.kind, out.verdict, out.recovered) == ("verdict", "approve", True)


def test_recovered_approve_with_blocking_findings_becomes_changes() -> None:
    text = "- [BLOCKING] data loss a.py:1\nSTAFF_RESULT: review approve #7"
    out = extract_outcome("failed", "", _events(text))
    assert (out.verdict, out.blocking) == ("changes", 1)


def test_failed_run_without_verdict() -> None:
    assert extract_outcome("failed", "", _events("crashed")).kind == "failed_no_verdict"


# Recorded on 2026-11-29 from hub run-b50f789a6726 (code-reviewer, provider=codex),
# which reviewed Runner_Dashboard#4767 at 1bf43d5 and approved it with one
# [NONBLOCKING] finding. Codex CLI writes the reviewer's final message into an
# ``item.completed`` event; Claude writes ``assistant``/``result``.
# The dispatch host is spelled with the private-topology guard's documented
# example, not the machine that actually ran it.
_CODEX_EVENTS: list[dict[str, object]] = [
    {"seq": 1, "kind": "queued", "text": "queued on hub-a for codex"},
    {"seq": 2, "kind": "worktree", "text": "staff-worktrees/Runner_Dashboard on staff/code-reviewer-4767"},
    {"seq": 3, "kind": "start", "text": "codex (codex) in staff-worktrees/Runner_Dashboard"},
    {"seq": 4, "kind": "text", "text": "Reading additional input from stdin..."},
    {"seq": 5, "kind": "item.completed", "text": "I’ll review the exact PR head and report findings."},
    {"seq": 6, "kind": "heartbeat", "text": '{"elapsed": 60.1}'},
    {
        "seq": 7,
        "kind": "item.completed",
        "text": (
            "Reviewed exact head `aaaaaaa` against all six checklist items. No blocking findings.\n"
            "- [NONBLOCKING] `changes/4547-shepherd-fetch-retry.md:3` claims inaccessible-repo "
            "reports will improve. Limit the summary to transient transport recovery.\n"
            "Read `tests/unit/test_merge_shepherd_fetch_retry_4547.py`; probes passed.\n"
            "STAFF_RESULT: review approve #4767 @aaaaaaa"
        ),
    },
    {"seq": 8, "kind": "exit", "text": "exit code 0 → succeeded"},
]


def test_outcome_reads_the_codex_item_completed_final_message() -> None:
    """A Codex review body must survive extraction, or the ledger grades it a rubber stamp."""
    out = extract_outcome("succeeded", "review approve #4767 @aaaaaaa", _CODEX_EVENTS)
    assert (out.kind, out.verdict, out.blocking) == ("verdict", "approve", 0)
    assert "STAFF_RESULT" in out.text
    assert "changes/4547-shepherd-fetch-retry.md:3" in out.text


def test_codex_item_completed_blocking_findings_are_counted() -> None:
    """The same event kind carries findings, so [BLOCKING] lines must not be lost."""
    events = [dict(e) for e in _CODEX_EVENTS]
    events[-2]["text"] = "- [BLOCKING] unbounded retry loop a.py:41\nSTAFF_RESULT: review approve #4767 @aaaaaaa"
    out = extract_outcome("succeeded", "review approve #4767 @aaaaaaa", events)
    assert (out.verdict, out.blocking) == ("changes", 1)


def test_codex_run_without_verdict_keeps_the_empty_body_guard() -> None:
    """Fallback text stays provider-scoped, so an evidence-less changes verdict still blocks.

    Widening STAFF_RESULT scanning to Codex events must not make arbitrary
    command-output items count as the review body: the armd guard that refuses
    to treat a blank-body ``changes`` as an approve depends on it.
    """
    events = [{"seq": 1, "kind": "item.completed", "text": "cmd output: 42 files touched"}]
    out = extract_outcome("failed", "", events)
    assert out.kind == "failed_no_verdict"
    assert out.text == ""


def test_ledger_keeps_a_codex_approve_as_evidence_and_not_a_rubber_stamp(ledger: Ledger) -> None:
    out = extract_outcome("succeeded", "review approve #4767 @aaaaaaa", _CODEX_EVENTS)
    ledger.ingest(
        Verdict(
            "Runner_Dashboard",
            4767,
            HEAD,
            out.verdict,
            "codex",
            "run-b50f789a6726",
            "gpt-6.1-sol",
            blocking=out.blocking,
            summary=out.text[-SUMMARY_LIMIT:],
        )
    )
    blocked, approved = ledger.state("Runner_Dashboard", 4767, HEAD)
    assert (blocked, approved) == (False, True)


def _live(**kw: object) -> LiveHead:
    base: dict[str, object] = {"head_sha": HEAD, "state": "OPEN", "draft": False, "labels": (), "title": "fix"}
    base.update(kw)
    return LiveHead(**base)  # type: ignore[arg-type]


def _gate(live: LiveHead, *, blocked: bool = False, holds: frozenset[tuple[str, int]] = frozenset()) -> str:
    d = arm_gate("Tools", 7, HEAD, live, holds=holds, blocked=blocked)
    return d.reason if d.action != "arm" else "arm"


def test_arm_gate_arms_same_open_unheld_head() -> None:
    assert _gate(_live()) == "arm"


def test_arm_gate_order_matches_armd() -> None:
    assert _gate(_live(labels=("do-not-merge",))) == "hold_label"
    assert _gate(_live(), holds=frozenset({("Tools", 7)})) == "held_pr"
    assert _gate(_live(state="MERGED")) == "not_open"
    assert _gate(_live(draft=True)) == "draft"
    assert _gate(_live(), blocked=True) == "blocked_head"
    assert _gate(_live(head_sha=NEW)) == "head_moved"
    # A hold outranks a moved head (armd checks holds first).
    assert _gate(_live(head_sha=NEW, labels=("hold",))) == "hold_label"


def test_arm_gate_head_moved_requests_requeue() -> None:
    d = arm_gate("Tools", 7, HEAD, _live(head_sha=NEW), holds=frozenset(), blocked=False)
    assert d.action == "requeue"


def test_seeded_holds_include_box_static_holds() -> None:
    for key in [("Tools_Private", 2191), ("Tools_Private", 2195), ("Runner_Dashboard", 4253), ("AffineDrift", 5562)]:
        assert key in HELD_PRS
        assert _gate(_live(), holds=HELD_PRS) == "arm"  # other PRs unaffected


def test_recovery_ignores_prose_that_is_not_a_staff_result_line() -> None:
    out = extract_outcome("failed", "", _events("I will review approve #7 later\nno verdict"))
    assert out.kind == "failed_no_verdict"


def test_attempts_at_head(ledger: Ledger) -> None:
    for run in ("run-1", "run-2", "run-3"):
        ledger.record_dispatch("Tools", 7, HEAD, run_id=run, round_no=1, provider="claude")
    ledger.mark_handled("run-1", outcome="failed_no_verdict")
    ledger.mark_handled("run-2", outcome="approve:arm:exact_head_approval")
    assert ledger.attempts_at("Tools", 7, HEAD) == {"pending": 1, "done": 1, "failed": 1}
    assert ledger.attempts_at("Tools", 7, NEW) == {"pending": 0, "done": 0, "failed": 0}


# --- RD#4807: ledger supplies the armer's exact-head evidence ---


def test_ledger_review_passes_track_effective_approve_at_head(tmp_path: Path) -> None:
    from coordination.merge_shepherd_exact_head import pass_at_head

    head, other = "a" * 40, "b" * 40
    ledger = Ledger(tmp_path / "l.sqlite3")
    assert ledger.review_passes("Tools", 7, head) == ()
    ledger.ingest(Verdict("Tools", 7, head, "approve", "claude", "run-1", "sonnet", summary="ok a.py:1"))
    passes = ledger.review_passes("Tools", 7, head)
    assert [(p.pr, p.head_sha, p.verdict, p.reviewer_model) for p in passes] == [(7, head, "approve", "sonnet")]
    assert pass_at_head(passes, pr=7, head_sha=head) == (True, "exact_head_pass")
    assert ledger.review_passes("Tools", 7, other) == ()
    ledger.mark_blocked("Tools", 7, head, why="objection")
    assert ledger.review_passes("Tools", 7, head) == ()
    ledger.override("Tools", 7, head, operator="dieter", reason="cleared")
    assert ledger.review_passes("Tools", 7, head) == ()  # an override never supplies an approval


# --- #4888: distinct standing providers for the playbook shadow ---


def test_approved_providers_lists_distinct_families_at_the_exact_head(ledger: Ledger) -> None:
    ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "codex", "run-1", "sol", summary="ok a.py:1"))
    ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "claude", "run-2", "opus", summary="ok a.py:2"))
    ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "codex", "run-3", "sol", summary="ok a.py:3"))
    assert ledger.approved_providers("Tools", 7, HEAD) == ("codex", "claude")
    assert ledger.approved_providers("Tools", 7, NEW) == ()


def test_approved_providers_treats_a_changes_without_blocking_as_an_approve(ledger: Ledger) -> None:
    ledger.ingest(Verdict("Tools", 7, HEAD, "changes", "claude", "run-1", "opus", summary="ok a.py:1"))
    assert ledger.approved_providers("Tools", 7, HEAD) == ("claude",)


def test_approved_providers_is_empty_after_a_sticky_block_or_override(ledger: Ledger) -> None:
    ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "codex", "run-1", "sol", summary="ok a.py:1"))
    ledger.mark_blocked("Tools", 7, HEAD, why="objection")
    assert ledger.approved_providers("Tools", 7, HEAD) == ()
    ledger.override("Tools", 7, HEAD, operator="dieter", reason="cleared")
    assert ledger.approved_providers("Tools", 7, HEAD) == ()


def test_blocked_rows_need_a_lowercase_7_to_40_hex_head(ledger: Ledger) -> None:
    """#5303 pin: box rows keep the same head gate after moving to the shared validator."""
    rows = f"Tools 1 {HEAD[:7]} ok\nTools 2 {HEAD} ok\nTools 3 {HEAD[:6]} short\nTools 4 {'A' * 8} upper\n"
    rows += f"Tools 5 {HEAD}a long\nTools 6 xyz12345 nonhex\n"
    assert ledger.import_box_state(holds="", blocked=rows, overrides="") == {"holds": 0, "blocked": 2, "overrides": 0}
