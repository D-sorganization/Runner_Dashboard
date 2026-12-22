"""Hold-family guards for child dispatch (RD #5251).

``can_dispatch_child`` must agree with the board gate (``board_gate.py``) about
``board:deferred``: an issue the Board has deferred is not dispatchable, even
when no other hold label is present.
"""

from __future__ import annotations

from code_requests.executor_coordination import can_dispatch_child
from code_requests.executor_models import ChildExecutionRecord, ExecutorTier


def _child(issue_number: int | None = 10) -> ChildExecutionRecord:
    return ChildExecutionRecord(
        key="c1",
        repository="Runner_Dashboard",
        title="deferred child",
        issue_number=issue_number,
        tier=ExecutorTier.OLLAMA,
        task_class="feature",
    )


def _free_claim(_repo: str, _issue: int) -> dict[str, object]:
    return {"available": True, "held": False}


def test_board_deferred_child_is_not_dispatchable() -> None:
    can_run, reason = can_dispatch_child(_child(), "local", labels=["board:deferred"], claim_check_fn=_free_claim)
    assert can_run is False
    assert "board:deferred" in reason


def test_board_deferred_is_refused_before_the_issue_number_bypass() -> None:
    can_run, reason = can_dispatch_child(_child(None), "local", labels=["board:deferred"])
    assert can_run is False
    assert "board:deferred" in reason


def test_ordinary_label_still_dispatchable() -> None:
    can_run, reason = can_dispatch_child(_child(), "local", labels=["bug"], claim_check_fn=_free_claim)
    assert (can_run, reason) == (True, "available")


def test_do_not_automate_refusal_still_holds() -> None:
    can_run, reason = can_dispatch_child(
        _child(), "local", labels=["do-not-automate", "board:deferred"], claim_check_fn=_free_claim
    )
    assert can_run is False
    assert "do-not-automate" in reason
