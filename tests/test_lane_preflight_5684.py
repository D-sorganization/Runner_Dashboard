"""Lane launch preflight (#5684): eligible identity + no relaunch on a blocked head."""

from __future__ import annotations

import pytest
from staff.lane_preflight import check_lane_launch

HEAD = "a" * 40
NEW_HEAD = "b" * 40


def _check(**overrides: object):  # type: ignore[no-untyped-def]
    kwargs: dict[str, object] = {
        "lane_identity": "d-sorggeneralagent[bot]",
        "provider": "Muse",
        "repo": "Runner_Dashboard",
        "pr": 5684,
        "head_sha": HEAD,
    }
    kwargs.update(overrides)
    return check_lane_launch(**kwargs)  # type: ignore[arg-type]


def test_eligible_lane_with_no_blockers_may_launch() -> None:
    verdict = _check()
    assert verdict.allowed is True
    assert verdict.reasons == ()


def test_same_blocked_head_must_not_relaunch() -> None:
    verdict = _check(blocked_heads=(HEAD,))
    assert verdict.allowed is False
    assert any("blocked" in r for r in verdict.reasons)


def test_blocked_prefix_still_matches_the_same_head() -> None:
    assert _check(blocked_heads=(HEAD[:8],)).allowed is False


def test_new_head_after_a_block_may_launch() -> None:
    assert _check(head_sha=NEW_HEAD, blocked_heads=(HEAD,)).allowed is True


@pytest.mark.parametrize("identity", ["", "   ", "dieterolson", "DieterOlson", "ghp_exampletoken"])
def test_ineligible_identity_is_refused(identity: str) -> None:
    verdict = _check(lane_identity=identity)
    assert verdict.allowed is False
    assert any("identity" in r for r in verdict.reasons)


def test_known_blocker_refuses_launch() -> None:
    verdict = _check(known_blockers=("held PR",))
    assert verdict.allowed is False
    assert any("held PR" in r for r in verdict.reasons)


@pytest.mark.parametrize(
    "overrides",
    [
        {"lane_identity": True},
        {"lane_identity": None},
        {"provider": ""},
        {"provider": 3.5},
        {"repo": ""},
        {"pr": True},
        {"pr": 0},
        {"pr": -1},
        {"pr": 1.5},
        {"pr": float("nan")},
        {"pr": float("inf")},
        {"head_sha": "not-a-sha"},
        {"head_sha": 123},
        {"blocked_heads": ("zzz",)},
        {"blocked_heads": (True,)},
        {"identity_eligible": 1},
        {"identity_eligible": "yes"},
        {"known_blockers": ("",)},
        {"known_blockers": (float("nan"),)},
    ],
)
def test_contract_violations_raise_value_error(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        _check(**overrides)


def test_hub_dispatch_refuses_a_blocked_head_before_launch(tmp_path: object) -> None:
    import asyncio
    from pathlib import Path

    from staff.review_arm.hub_port import RDHubPort
    from staff.review_arm.ledger import Ledger
    from staff.review_arm.policy import Candidate, Decision
    from staff.review_arm.settings import Settings

    settings = Settings(enabled=True, repos=("Tools",), ledger_path=Path(str(tmp_path)) / "l.sqlite3")  # type: ignore[arg-type]
    ledger = Ledger(settings.ledger_path)
    ledger.mark_blocked("Tools", 7, HEAD, why="blocking verdict")
    loop = asyncio.new_event_loop()
    try:
        hub = RDHubPort(settings=settings, ledger=ledger, loop=loop, store=object(), notify=lambda *a: None)
        with pytest.raises(RuntimeError, match="preflight refused"):
            hub.dispatch(Candidate("Tools", 7, HEAD), Decision("dispatch", "test", provider="claude"))
    finally:
        loop.close()


def test_ineligible_flag_refuses_launch() -> None:
    verdict = _check(identity_eligible=False)
    assert verdict.allowed is False
    assert any("identity" in r for r in verdict.reasons)
