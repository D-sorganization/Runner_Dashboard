"""Child cleanup must only release the epoch its pipeline acquired (#5623)."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from code_requests.executor_models import ChildExecutionState, ChildIssuePayload
from code_requests.executor_stage import ExecutorPipeline
from code_requests.executor_store import PipelineSnapshot
from coordination import claim_state, claims
from coordination.rm_scripts import ScriptResult

REPO = "Runner_Dashboard"
ISSUE = 5623


def _pipeline(**hooks: Any) -> ExecutorPipeline:
    pipeline = ExecutorPipeline(
        "cr-epoch",
        claim_check_fn=lambda *_: {"held": False},
        label_fetch_fn=lambda *_: [],
        **hooks,
    )
    pipeline.initialize(
        [ChildIssuePayload(key="a", title="Work", repository=REPO, issue_number=ISSUE, acceptance_criteria=["ok"])]
    )
    return pipeline


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    store = claim_state.ClaimStateStore(tmp_path / "claims.db")
    monkeypatch.setattr(claim_state, "get_store", lambda: store)
    monkeypatch.setattr(claims, "check", lambda *_: {"held": False, "available": True})
    monkeypatch.setattr(claims, "evidence_fetch", lambda _: [])
    monkeypatch.setattr(claims, "classify_release_reason", lambda *a, **kw: "completed")
    monkeypatch.setattr(claims, "record_job_claim_activity", lambda **kw: None)
    runner = Mock(return_value=ScriptResult(0, '{"ok":true,"receipt":"posted"}', ""))
    monkeypatch.setattr(claims, "run_module", runner)
    yield runner
    store.close()


def _restore(pipeline: ExecutorPipeline) -> ExecutorPipeline:
    snapshot = PipelineSnapshot.model_validate_json(pipeline.snapshot().model_dump_json())
    return ExecutorPipeline.from_snapshot(snapshot)


@pytest.mark.parametrize("event", ["merged", "failed"])
def test_stale_snapshot_cannot_close_same_session_successor(mirror: Mock, event: str) -> None:
    pipeline = _pipeline()
    assert pipeline.dispatch_child("a")[0]
    stale = _restore(pipeline)
    pipeline.report_failed("a", "retry")
    assert pipeline.dispatch_child("a")[0]
    store = claim_state.get_store()
    successor = store.read(REPO, ISSUE)
    assert successor and successor.token == 2
    mirror.reset_mock()
    if event == "merged":
        stale.report_merged("a")
    else:
        stale.report_failed("a", "late failure")
    assert store.read(REPO, ISSUE) == successor
    mirror.assert_not_called()
    assert "lease_token" not in pipeline.get_rollup().model_dump_json()
    _restore(pipeline).report_merged("a")
    assert store.read(REPO, ISSUE) is None
    assert [e["event"] for e in store.claim_log(REPO, ISSUE)] == ["minted", "released", "reclaimed", "released"]


def test_pre_token_snapshot_never_uses_force_release(mirror: Mock) -> None:
    pipeline = _pipeline()
    assert pipeline.dispatch_child("a")[0]
    data = pipeline.snapshot().model_dump()
    data.pop("lease_tokens", None)
    mirror.reset_mock()
    restored = ExecutorPipeline.from_snapshot(PipelineSnapshot.model_validate(data))
    restored.report_merged("a")
    mirror.assert_not_called()
    assert claim_state.get_store().read(REPO, ISSUE) is not None
    assert any("lease" in line and "skipped" in line for line in restored.audit_log)


@pytest.mark.parametrize("bad", [None, 0, -1, 2**63, True, "1", 1.0])
def test_no_dispatch_with_unusable_epoch(bad: object) -> None:
    result = {"lease": {"receipt": "posted"}, "lease_token": bad}
    pipeline = _pipeline(lease_poster_fn=lambda *a, **kw: result)
    ok, reason = pipeline.dispatch_child("a")
    assert not ok and "lease" in reason
    assert pipeline.children["a"].state == ChildExecutionState.QUEUED


@pytest.mark.parametrize("bad", [True, "1", 1.0, 0, 2**63])
def test_snapshot_does_not_coerce_epochs(bad: object) -> None:
    with pytest.raises(ValueError, match="lease_tokens"):
        PipelineSnapshot.model_validate({"code_request_id": "cr", "lease_tokens": {"a": bad}})


@pytest.mark.parametrize("failure", ["malformed", "post", "release"])
def test_lease_errors_keep_epoch_private_after_restart(failure: str, caplog: pytest.LogCaptureFixture) -> None:
    epoch = 87654321
    error = RuntimeError(f"rejected lease_token={epoch}")
    post = Mock(return_value={"lease_token": str(epoch) if failure == "malformed" else epoch})
    if failure == "post":
        post.side_effect = error
    release = Mock(side_effect=error)
    pipeline = _pipeline(lease_poster_fn=post, lease_releaser_fn=release)
    ok, reason = pipeline.dispatch_child("a")
    if failure == "release":
        assert ok
        pipeline.report_merged("a")
        release.assert_called_once()
        assert pipeline.snapshot().lease_tokens == {"a": epoch}
    else:
        assert not ok and "lease_error" in reason
        release.assert_not_called()
    rollup = _restore(pipeline).get_rollup().model_dump_json()
    assert "failed" in rollup
    assert str(epoch) not in rollup
    assert str(epoch) not in reason
    assert str(epoch) not in caplog.text


@pytest.mark.parametrize("outcome", ["recovered", "unavailable", "closed", "replaced"])
def test_retry_after_interrupted_release_cannot_reuse_a_snapshot_epoch(mirror: Mock, outcome: str) -> None:
    pipeline = _pipeline()
    assert pipeline.dispatch_child("a")[0]
    stale = _restore(pipeline)
    store = claim_state.get_store()
    original = store.read(REPO, ISSUE)
    assert original is not None
    mirror.return_value = ScriptResult(130, "", "timed out")
    pipeline.report_failed("a", "retry")
    assert pipeline.snapshot().lease_tokens == {"a": original.token}
    if outcome in ("closed", "replaced"):
        stale_copy = _restore(stale)
        mirror.return_value = ScriptResult(0, '{"ok":true}', "")
        stale_copy.report_merged("a")
        assert store.read(REPO, ISSUE) is None
        if outcome == "replaced":
            assert store.try_acquire(REPO, ISSUE, agent=original.agent, session=original.session).acquired

    if outcome != "unavailable":
        mirror.return_value = ScriptResult(0, '{"ok":true}', "")
    mirror.reset_mock()
    retry = ExecutorPipeline.from_snapshot(
        PipelineSnapshot.model_validate_json(pipeline.snapshot().model_dump_json()), label_fetch_fn=lambda *_: []
    )
    ok, _ = retry.dispatch_child("a")
    if outcome in ("unavailable", "replaced"):
        assert not ok
        assert retry.children["a"].state == ChildExecutionState.QUEUED
        assert retry.snapshot().lease_tokens == {"a": original.token}
        assert not any(call.args[0] == "post_agent_lease" for call in mirror.call_args_list)
        return
    assert ok
    successor = store.read(REPO, ISSUE)
    mirror.reset_mock()
    stale.report_merged("a")
    assert successor is not None and store.read(REPO, ISSUE) == successor
    assert successor.token == original.token + 1
    mirror.assert_not_called()
    retry.report_merged("a")
    assert store.read(REPO, ISSUE) is None


@pytest.mark.parametrize("retry", [False, True])
def test_queued_snapshot_cannot_adopt_another_dispatch_epoch(mirror: Mock, retry: bool) -> None:
    pipeline = _pipeline()
    if retry:
        assert pipeline.dispatch_child("a")[0]
        pipeline.report_failed("a", "retry")
    queued = PipelineSnapshot.model_validate_json(pipeline.snapshot().model_dump_json())
    duplicate = ExecutorPipeline.from_snapshot(queued, label_fetch_fn=lambda *_: [])

    assert pipeline.dispatch_child("a")[0]
    store = claim_state.get_store()
    active = store.read(REPO, ISSUE)
    assert active is not None
    mirror.reset_mock()

    ok, _ = duplicate.dispatch_child("a")
    duplicate.report_failed("a", "late report from duplicate executor")
    assert store.read(REPO, ISSUE) == active
    assert not ok
    assert duplicate.snapshot().lease_tokens == {}
    mirror.assert_not_called()

    pipeline.report_merged("a")
    assert store.read(REPO, ISSUE) is None
