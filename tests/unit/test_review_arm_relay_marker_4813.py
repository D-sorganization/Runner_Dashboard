"""RM #3140: a review-arm relay of an approve bound Signal 5 nothing, so arms refused.

``RDHubPort.post_findings`` (``backend/staff/review_arm/hub_port.py``) republishes a reviewer's
final message verbatim. RD #4821 correctly stopped an ``escalate`` relay from becoming a veto;
the other half of the same gap stayed open. Measured 2026-12-01 against the live RD #4813 thread
at head ``8942548``: a relay ending in
``STAFF_RESULT: review approve #4813 @8942548`` — the very verdict the hub arms on — yields
``parse_issue_comments -> []`` in ``shared_scripts/independent_exact_head_review.py`` (Signal 5,
read by ``scripts/automerge_guard.py --arm``), which holds with
``no independent exact-head verdict at current head (no_independent_verdict_at_head)``. The
approval was real and cross-provider; only its publishing format was invisible.

The fix stays narrow, and these tests pin both directions: the relay binds exactly what its run
proved and nothing more, so an explicit owner hold (RM #3091) and every non-approve outcome keep
behaving as before.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from staff.independent_exact_head_verdict import INDEPENDENT_REVIEW_MARKER
from staff.review_arm import relay_publish
from staff.review_arm.hub_port import COMMENT_LIMIT, RDHubPort
from staff.review_arm.ledger import Ledger
from staff.review_arm.relay_publish import RelayPublishError, compose_relay_body, stored_result_defect
from staff.review_arm.settings import Settings
from staff.review_arm.verdicts import RunOutcome

from shared_scripts.independent_exact_head_review import (
    parse_independent_review_comment,
    parse_issue_comments,
)

pytestmark = pytest.mark.unit

PR = 4813


def _head(pin: str) -> str:
    """Expand a live 7-char head pin to a 40-char head.

    A literal 40-hex value reads as a high-entropy string to detect-secrets and drifts the
    audited baseline (RD #4251 fixtures avoid them for the same reason), while the relay only
    ever cites the short pin and ``head_sha_matches`` resolves it by prefix.
    """
    return (pin + "0" * 40)[:40]


HEAD = _head("8942548")
RUN = "run-b61c6efb20cd"
MODEL = "claude-sonnet-4-6"
HUB_LOGIN = "d-sorg-runner-dashboard[bot]"
APPROVE = RunOutcome("verdict", "approve", 0, False, HEAD[:7], "no [BLOCKING] findings")


def _body(
    *,
    head: str = HEAD,
    outcome: RunOutcome = APPROVE,
    reviewer_model: str = MODEL,
) -> str:
    body, _ = compose_relay_body(run_id=RUN, head=head, text="", outcome=outcome, reviewer_model=reviewer_model)
    return body


def _parse(body: str) -> Any:
    return parse_independent_review_comment(
        body, created_at="2026-12-01T12:00:00Z", html_url="x", reviewer_login=HUB_LOGIN
    )


def test_approve_relay_marker_is_parsed_by_signal5_at_the_full_head() -> None:
    """The marker the relay gains is a verdict row, not prose: RD #4813 arm refusal ends."""
    row = _parse(_body())

    assert row is not None
    assert (row.verdict, row.head_sha, row.reviewer_model) == ("PASS", HEAD, MODEL)


def test_relayed_marker_clears_signal5_for_a_qwen_authored_head() -> None:
    """End-to-end shape of the RM #3140 report: hub-published, trusted, and holding nothing."""
    from shared_scripts.independent_exact_head_review import independent_review_hold_reason

    item = {"user": {"login": HUB_LOGIN}, "body": _body(), "created_at": "2026-12-01T12:00:00Z"}

    rows = parse_issue_comments([item])
    assert rows
    assert independent_review_hold_reason(rows, head_sha=HEAD, author_model="qwen-rd-4808") == []


# ── Ordering: Signal 5 keeps the LAST verdict token of a raw body ─────────────────────


def test_marker_outranks_a_stale_rejection_quoted_in_the_relayed_prose() -> None:
    """Round-2 relays cite the objection they answered; that token must not govern the head.

    RD's reader scans the raw body and keeps the last ``_VERDICT_AT_SHA`` match, so a marker
    placed *before* the verbatim text loses the comment to a superseded ``FIX-NEEDED@<old head>``
    the reviewer quotes — reproducing the same ``no_independent_verdict_at_head`` on the head the
    reviewer just approved.
    """
    prose = (
        "Round 2: the earlier FIX-NEEDED@0bc4ff65 is resolved by the push.\n"
        f"STAFF_RESULT: review approve #{PR} @{HEAD[:7]}"
    )
    body, _ = compose_relay_body(run_id=RUN, head=HEAD, text=prose, outcome=APPROVE, reviewer_model=MODEL)

    row = _parse(body)
    assert row is not None and (row.verdict, row.head_sha) == ("PASS", HEAD)


def test_marker_survives_the_comment_length_cap() -> None:
    """A 60k relay must not truncate away the only part any gate can read."""
    body, _ = compose_relay_body(
        run_id=RUN, head=HEAD, text="x" * (COMMENT_LIMIT + 1000), outcome=APPROVE, reviewer_model=MODEL
    )

    assert len(body) <= COMMENT_LIMIT
    assert _parse(body) is not None


# ── Pins: the relay still binds nothing it did not earn ───────────────────────────────


def test_escalate_relay_carries_no_marker() -> None:
    """RD #4821 stays fixed: an infra escalation states no verdict, so it publishes none."""
    escalate = RunOutcome("verdict", "escalate", 0, False, HEAD[:7], "evidence unavailable")

    assert _parse(_body(outcome=escalate)) is None


def test_changes_relay_carries_no_pass_marker() -> None:
    """A reviewer who said ``changes`` is never relayed as an approval it did not give."""
    changes = RunOutcome("verdict", "changes", 2, False, HEAD[:7], "[BLOCKING] a.py:1")

    assert _parse(_body(outcome=changes)) is None


@pytest.mark.parametrize("kind", ["pending", "no_verdict", "failed_no_verdict"])
def test_undetermined_run_outcome_carries_no_marker(kind: str) -> None:
    assert _parse(_body(outcome=RunOutcome(kind))) is None


def test_verdict_pinned_to_another_head_carries_no_marker() -> None:
    """The author pushed since the review: a stale approve must not bind the new head."""
    moved = RunOutcome("verdict", "approve", 0, False, "0bc4ff6", "looks good")

    assert _parse(_body(outcome=moved)) is None


def test_unnamed_reviewer_model_carries_no_marker() -> None:
    """Never borrow the builder's ``unknown`` fallback: it is independent of every author."""
    assert _parse(_body(reviewer_model="")) is None
    assert _parse(_body(reviewer_model="   ")) is None


def test_head_not_matching_the_reviewed_pin_carries_no_marker() -> None:
    assert _parse(_body(head="")) is None
    assert _parse(_body(head="not-a-sha")) is None


def test_verdict_without_a_head_pin_carries_no_marker() -> None:
    """An approve that named no commit cannot be bound to the head the hub happens to hold."""
    unpinned = RunOutcome("verdict", "approve", 0, False, "", "looks good")

    assert _parse(_body(outcome=unpinned)) is None


# ── The call site posts what the builders return ──────────────────────────────────────


class _Store:
    """Run store: ``model`` None means the run record is unreadable."""

    def __init__(self, model: str | None) -> None:
        self._model = model

    def get_run(self, run_id: str) -> Any:
        if self._model is None:
            return None
        return SimpleNamespace(
            model=self._model,
            status="succeeded",
            outcome=f"review approve #{PR} @{HEAD[:7]}",
        )

    def events_after(self, *_a: Any) -> list[dict[str, Any]]:
        return [
            {
                "seq": 1,
                "kind": "result",
                "text": f"no [BLOCKING] findings\nSTAFF_RESULT: review approve #{PR} @{HEAD[:7]}",
            }
        ]


def _port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    store: _Store,
    name: str,
    *,
    author: str = HUB_LOGIN,
    reads: list[tuple[str, int]] | None = None,
    notes: list[Any] | None = None,
    stored_body: str | None = None,
) -> tuple[RDHubPort, list[str]]:
    posted: list[str] = []

    def capture(repo: str, pr: int, body: str, token: str) -> int:
        posted.append(body)
        return 991

    def read_back(repo: str, comment_id: int, token: str) -> dict[str, Any]:
        if reads is not None:
            reads.append((repo, comment_id))
        return {
            "id": comment_id,
            "user": {"login": author, "type": "Bot" if author == HUB_LOGIN else "User"},
            "body": posted[-1] if stored_body is None else stored_body,
        }

    monkeypatch.setattr(relay_publish, "mint_app_token", lambda _repo: "app-token")
    monkeypatch.setattr(
        relay_publish, "probe_github_user", lambda _token: (403, {"message": "Resource not accessible by integration"})
    )
    monkeypatch.setattr(relay_publish, "post_relay_comment", capture)
    monkeypatch.setattr(relay_publish, "read_stored_comment", read_back)
    port = RDHubPort(
        settings=Settings(enabled=True, repos=("Runner_Dashboard",), ledger_path=tmp_path / name),
        ledger=Ledger(tmp_path / name),
        loop=Mock(spec=asyncio.AbstractEventLoop),
        store=store,
        notify=(lambda *_a: None) if notes is None else (lambda *a: notes.append(a)),
    )
    return port, posted


APPROVE_TEXT = f"no [BLOCKING] findings\nSTAFF_RESULT: review approve #{PR} @{HEAD[:7]}"


def test_post_findings_publishes_the_marker_on_the_relayed_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port, posted = _port(tmp_path, monkeypatch, _Store(MODEL), "l1.sqlite3")

    port.post_findings("Runner_Dashboard", PR, HEAD, RUN, APPROVE_TEXT)

    assert len(posted) == 1
    row = _parse(posted[0])
    assert row is not None and (row.verdict, row.head_sha, row.reviewer_model) == ("PASS", HEAD, MODEL)


def test_post_findings_is_unchanged_when_the_run_named_no_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port, posted = _port(tmp_path, monkeypatch, _Store(""), "l2.sqlite3")

    port.post_findings("Runner_Dashboard", PR, HEAD, RUN, APPROVE_TEXT)

    assert "Independent Exact-Head Acceptance Review" not in posted[0]
    assert posted[0].startswith(f"Exact-head review relay ({RUN}) at `{HEAD[:8]}`")


def test_post_findings_survives_an_unreadable_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreadable run posts today's prose: a missing read never fabricates a verdict."""
    port, posted = _port(tmp_path, monkeypatch, _Store(None), "l3.sqlite3")

    port.post_findings("Runner_Dashboard", PR, HEAD, RUN, "whatever the reviewer said")

    assert posted == [
        f"Exact-head review relay ({RUN}) at `{HEAD[:8]}`; the reviewer's final output verbatim:\n\n"
        "whatever the reviewer said"
    ]


# ── RM #3140: the stored comment's publisher, not the POST's word ────────────────────


def test_relay_read_back_as_the_hub_bot_is_certified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hub-published marker is the one relay that Signal 5 can actually bind, so it passes quietly."""
    reads: list[tuple[str, int]] = []
    notes: list[Any] = []
    port, posted = _port(tmp_path, monkeypatch, _Store(MODEL), "l4.sqlite3", reads=reads, notes=notes)

    port.post_findings("Runner_Dashboard", PR, HEAD, RUN, APPROVE_TEXT)

    assert reads == [("Runner_Dashboard", 991)]
    assert notes == [] and _parse(posted[0]) is not None


def test_relay_published_under_a_personal_login_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The RD #4836 shape: the marker is on the thread, GitHub credits a human, and every gate ignores it.

    ``gh_client`` falls back to the hub's ``GH_TOKEN`` when the App mint fails, so the write lands as
    that personal login and Signal 5 drops it — yet today's relay still reports itself a success.
    """
    notes: list[Any] = []
    port, posted = _port(tmp_path, monkeypatch, _Store(MODEL), "l5.sqlite3", author="dieterolson", notes=notes)

    with pytest.raises(RelayPublishError, match="dieterolson"):
        port.post_findings("Runner_Dashboard", PR, HEAD, RUN, APPROVE_TEXT)

    assert INDEPENDENT_REVIEW_MARKER in posted[0]
    assert notes and "relay_publisher_mismatch" in str(notes[0][1])


def test_relay_without_a_marker_still_certifies_its_publisher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Even a prose-only relay must be stored under the App identity."""
    reads: list[tuple[str, int]] = []
    port, _posted = _port(tmp_path, monkeypatch, _Store(""), "l6.sqlite3", reads=reads)

    port.post_findings("Runner_Dashboard", PR, HEAD, RUN, APPROVE_TEXT)

    assert reads == [("Runner_Dashboard", 991)]


def test_stored_marker_at_another_head_is_not_certified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub stored a body that binds no PASS at the reviewed head: the relay must not claim one."""
    old = _head("0bc4ff6")
    stale = _body(head=old, outcome=RunOutcome("verdict", "approve", 0, False, old[:7], "approved"))
    notes: list[Any] = []
    port, _posted = _port(tmp_path, monkeypatch, _Store(MODEL), "l7.sqlite3", notes=notes, stored_body=stale)

    with pytest.raises(RelayPublishError, match="head"):
        port.post_findings("Runner_Dashboard", PR, HEAD, RUN, APPROVE_TEXT)

    assert notes


def test_defect_rules_are_pure_and_fail_closed() -> None:
    def defect(stored: dict[str, Any], *, require_binding: bool = True) -> str:
        return stored_result_defect(
            stored, reviewer_model=MODEL, verdict="PASS", head=HEAD, require_binding=require_binding
        )

    assert defect({})
    inert_human = {"user": {"login": "dieterolson", "type": "User"}, "body": _body()}
    assert "dieterolson" in defect(inert_human)
    untrusted_bot = {"user": {"login": "dependabot[bot]", "type": "Bot"}, "body": _body()}
    assert defect(untrusted_bot)
    hub = {"user": {"login": HUB_LOGIN, "type": "Bot"}, "body": _body()}
    assert defect(hub) == ""
    assert defect(inert_human, require_binding=False)
    assert defect({"user": hub["user"], "body": "prose"}, require_binding=False) == ""
