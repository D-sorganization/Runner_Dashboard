"""Event-driven auto-arm worker (#4919).

Failing-first coverage: webhook dedupe, one lease per action, safe_arm_pr
delegation, pre-approval re-toggle, same-head refusal, hold preservation,
kill switch, canary allowlist, private-host exclusion, reconcile interval, and
hub serving-SHA comparison.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from auto_arm_contract import (
    RECONCILE_MAX_S,
    RECONCILE_MIN_S,
    ArmCandidate,
    AutoArmContractError,
    candidates_from_github,
    compare_serving_sha,
    decide,
    load_refusal_keys,
    reconcile_interval_s,
)
from auto_arm_store import AutoArmStore
from auto_arm_worker import ArmCommand, AutoArmWorker, DelegateResult
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routers import auto_arm as auto_arm_router
from serving_sha import hub_serving_status

HEAD = "a" * 40
OTHER = "b" * 40
REPO = "D-sorganization/Runner_Dashboard"
ENV = {"AUTO_ARM_DAEMON_ENABLED": "1", "AUTO_ARM_CANARY_REPOS": "Runner_Dashboard"}


def _candidate(**overrides: object) -> ArmCandidate:
    fields: dict[str, object] = {
        "event_id": "evt-1",
        "repo": REPO,
        "pr": 10,
        "head_sha": HEAD,
        "mergeable_state": "CLEAN",
        "checks_green": True,
        "draft": False,
        "is_open": True,
        "labels_known": True,
        "hold_labels": (),
        "body": "",
        "auto_merge_on": False,
        "in_merge_queue": False,
        "auto_merge_enabled_at": None,
        "approved_at": None,
        "evicted": False,
    }
    fields.update(overrides)
    return ArmCandidate(**fields)  # type: ignore[arg-type]


def _worker(tmp_path: Path, calls: list[ArmCommand], **kwargs: object) -> AutoArmWorker:
    store = kwargs.pop("store", None)
    if store is None:
        store = AutoArmStore(tmp_path / "auto_arm.db")
    env = kwargs.pop("env", ENV)
    return AutoArmWorker(
        store,  # type: ignore[arg-type]
        lambda command: calls.append(command) or DelegateResult(True, "armed", 0),
        env=env,  # type: ignore[arg-type]
        holds=kwargs.pop("holds", []),  # type: ignore[arg-type]
        machine=str(kwargs.pop("machine", "hub-a")),
        holder=str(kwargs.pop("holder", "proc-1")),
        now=kwargs.pop("now", lambda: 1_000.0),  # type: ignore[arg-type]
        refusals_path=kwargs.pop("refusals_path", None),  # type: ignore[arg-type]
        audit_sink=kwargs.pop("audit_sink", None),  # type: ignore[arg-type]
    )


def test_duplicate_event_delegates_once(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    first = worker.handle(_candidate())
    second = worker.handle(_candidate())
    assert first.delegated is True
    assert second.outcome == "duplicate"
    assert second.delegated is False
    assert len(calls) == 1


def test_second_holder_is_excluded_while_lease_is_held(tmp_path: Path) -> None:
    store = AutoArmStore(tmp_path / "auto_arm.db")
    assert store.acquire_lease("arm", "other-proc", now=1_000.0, ttl_s=120) is True
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls, store=store, holder="this-proc")
    result = worker.handle(_candidate())
    assert result.outcome == "lease_busy"
    assert calls == []
    store.release_lease("arm", "other-proc")
    retry = worker.handle(_candidate())
    assert retry.delegated is True
    assert len(calls) == 1


def test_delegate_argv_is_only_safe_arm_pr() -> None:
    argv = ArmCommand("arm", REPO, 10, HEAD, "evt-1").argv()
    assert any(part.endswith("safe_arm_pr.py") for part in argv)
    assert "--arm" in argv
    assert "--require-pass" in argv
    assert "--require-app-token" in argv
    assert "--match-head-commit" in argv
    assert HEAD in argv
    assert "--admin" not in argv
    assert "--retoggle" not in argv
    assert not any("label" in part.lower() for part in argv)


def test_same_head_success_does_not_double_fire(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    worker.handle(_candidate(event_id="evt-1"))
    again = worker.handle(_candidate(event_id="evt-2"))
    assert again.outcome == "already_acted"
    assert again.delegated is False
    assert len(calls) == 1


def test_retoggle_when_enabled_before_approval_and_not_queued(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    result = worker.handle(
        _candidate(
            auto_merge_on=True,
            in_merge_queue=False,
            auto_merge_enabled_at="2026-12-05T01:00:00Z",
            approved_at="2026-12-05T02:00:00Z",
        )
    )
    assert result.action == "retoggle"
    assert result.delegated is True
    assert calls[0].action == "retoggle"
    assert "--retoggle" in calls[0].argv()
    assert "--admin" not in calls[0].argv()


def test_no_retoggle_when_queue_membership_is_unknown(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    result = worker.handle(
        _candidate(
            auto_merge_on=True,
            in_merge_queue=None,
            auto_merge_enabled_at="2026-12-05T01:00:00Z",
            approved_at="2026-12-05T02:00:00Z",
        )
    )
    assert result.delegated is False
    assert result.outcome == "skip"
    assert calls == []


def test_enabled_after_approval_is_not_a_retoggle(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    result = worker.handle(
        _candidate(
            auto_merge_on=True,
            in_merge_queue=False,
            auto_merge_enabled_at="2026-12-05T03:00:00Z",
            approved_at="2026-12-05T02:00:00Z",
        )
    )
    assert result.delegated is False
    assert calls == []


def test_evicted_head_is_never_requeued(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    audits: list[dict[str, str]] = []
    worker = _worker(tmp_path, calls, audit_sink=audits.append)
    result = worker.handle(_candidate(evicted=True))
    assert result.outcome == "refused_same_head"
    assert calls == []
    assert audits and audits[0]["head_sha"] == HEAD
    assert audits[0]["event_id"] == "evt-1"
    later = worker.handle(_candidate(event_id="evt-9", evicted=False))
    assert later.outcome == "refused_same_head"
    assert calls == []


def test_arm_refusals_file_blocks_the_same_head(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    path.write_text(
        json.dumps({"refusals": [{"repo": REPO, "pr": 10, "head_sha": HEAD, "reason": "removed_from_merge_queue"}]}),
        encoding="utf-8",
    )
    assert (REPO.lower(), 10, HEAD) in {(r, p, s) for r, p, s in load_refusal_keys(path)}
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls, refusals_path=path)
    result = worker.handle(_candidate())
    assert result.outcome == "refused_same_head"
    assert calls == []


def test_corrupt_refusals_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(AutoArmContractError):
        load_refusal_keys(path)
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls, refusals_path=path)
    result = worker.handle(_candidate())
    assert result.outcome == "refusals_unreadable"
    assert calls == []


def test_hold_label_is_not_touched(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    result = worker.handle(_candidate(hold_labels=("do-not-merge",)))
    assert result.outcome == "hold"
    assert calls == []
    worker_src = (
        Path(__file__).resolve().parents[2].joinpath("backend", "auto_arm_worker.py").read_text(encoding="utf-8")
    )
    root = Path(__file__).resolve().parents[2]
    script_src = (root / "scripts" / "safe_arm_pr.py").read_text(encoding="utf-8")
    for src in (worker_src, script_src):
        assert "remove-label" not in src
        assert "/labels" not in src


def test_do_not_arm_body_skips_without_delegate(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    result = worker.handle(_candidate(body="Note: do-not-arm until the owner says otherwise"))
    assert result.outcome == "hold"
    assert calls == []


def test_body_hold_refusal_is_recorded_in_ledger(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls, refusals_path=path)
    result = worker.handle(_candidate(body="Owner ruling: do not merge until the follow-up ships."))
    assert result.outcome == "hold"
    assert calls == []
    stored = json.loads(path.read_text(encoding="utf-8"))
    key = f"{REPO}#10@{HEAD[:12]}"
    assert list(stored) == [key]
    assert stored[key]["reason"] == "REFUSED body_hold: matched 'do not merge'"


def test_hold_label_refusal_is_recorded_in_ledger(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls, refusals_path=path)
    result = worker.handle(_candidate(hold_labels=("needs-owner",)))
    assert result.outcome == "hold"
    assert calls == []
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored[f"{REPO}#10@{HEAD[:12]}"]["reason"] == "REFUSED label_hold: matched 'needs-owner'"


def test_author_boilerplate_is_not_a_refusal(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls, refusals_path=path)
    result = worker.handle(
        _candidate(body="Handoff\nNext step: independent exact-head review. Do not arm (this head).")
    )
    assert result.outcome == "armed"
    assert len(calls) == 1
    assert not path.exists()


def test_recorder_shaped_ledger_blocks_the_worker(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    path.write_text(
        json.dumps(
            {
                f"{REPO}#10@{HEAD[:12]}": {
                    "repo": REPO,
                    "pr": 10,
                    "head_sha": HEAD,
                    "reason": "REFUSED body_hold: matched 'do not merge'",
                    "recorded_at": "2026-12-06T00:00:00+00:00",
                }
            }
        ),
        encoding="utf-8",
    )
    assert (REPO.lower(), 10, HEAD.lower()) in load_refusal_keys(path)
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls, refusals_path=path)
    result = worker.handle(_candidate())
    assert result.outcome == "refused_same_head"
    assert calls == []


def test_kill_switch_pauses_before_any_delegate(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    audits: list[dict[str, str]] = []
    worker = _worker(
        tmp_path,
        calls,
        env={"AUTO_ARM_DAEMON_ENABLED": "0", "AUTO_ARM_CANARY_REPOS": "Runner_Dashboard"},
        audit_sink=audits.append,
    )
    result = worker.handle(_candidate())
    assert result.outcome == "paused"
    assert calls == []
    assert audits == []


def test_rd_hold_pauses_daemon_writes(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls, holds=[{"id": "auto-arm-daemon", "text": "pause", "active": True}])
    assert worker.handle(_candidate()).outcome == "paused"
    assert calls == []


def test_canary_allowlist_blocks_other_repos_and_an_empty_list(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    blocked = _worker(tmp_path, calls)
    assert blocked.handle(_candidate(repo="D-sorganization/Other")).outcome == "canary"
    empty = _worker(tmp_path / "empty", calls, env={"AUTO_ARM_DAEMON_ENABLED": "1", "AUTO_ARM_CANARY_REPOS": ""})
    assert empty.handle(_candidate()).outcome == "canary"
    assert calls == []


def test_private_host_is_never_armed_even_when_listed(tmp_path: Path) -> None:
    from private_topology_guard import _BLOCKED_HOSTNAME_TOKENS

    host = min(_BLOCKED_HOSTNAME_TOKENS)
    calls: list[ArmCommand] = []
    env = {"AUTO_ARM_DAEMON_ENABLED": "1", "AUTO_ARM_CANARY_REPOS": f"{host},Runner_Dashboard"}
    by_machine = _worker(tmp_path, calls, env=env, machine=host)
    assert by_machine.handle(_candidate()).outcome == "private_host"
    by_repo = _worker(tmp_path / "repo", calls, env=env, machine="hub-a")
    assert by_repo.handle(_candidate(repo=f"D-sorganization/{host}")).outcome == "private_host"
    assert calls == []


def test_reconcile_interval_is_deterministic_and_bounded() -> None:
    assert reconcile_interval_s({}) == 720
    assert RECONCILE_MIN_S <= 720 <= RECONCILE_MAX_S
    assert reconcile_interval_s({"AUTO_ARM_RECONCILE_INTERVAL_S": "600"}) == 600
    assert reconcile_interval_s({"AUTO_ARM_RECONCILE_INTERVAL_S": "900"}) == 900
    with pytest.raises(AutoArmContractError):
        reconcile_interval_s({"AUTO_ARM_RECONCILE_INTERVAL_S": "599"})
    with pytest.raises(AutoArmContractError):
        reconcile_interval_s({"AUTO_ARM_RECONCILE_INTERVAL_S": "901"})


def test_reconcile_uses_one_lease_and_arms_ready_candidates(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    store = worker.store
    assert store.acquire_lease("reconcile", "other", now=1_000.0) is True
    busy = worker.reconcile([_candidate(event_id="sweep-1")])
    assert busy[0].outcome == "lease_busy"
    assert calls == []
    store.release_lease("reconcile", "other")
    done = worker.reconcile(
        [
            _candidate(event_id="sweep-1"),
            _candidate(event_id="sweep-2", mergeable_state="BLOCKED", checks_green=False),
        ]
    )
    assert done[0].delegated is True
    assert done[1].delegated is False
    assert len(calls) == 1
    assert store.acquire_lease("reconcile", "other", now=1_000.0) is True


def test_has_hooks_is_eligible_and_blocked_is_not() -> None:
    assert decide(_candidate(mergeable_state="HAS_HOOKS")).action == "arm"
    assert decide(_candidate(mergeable_state="BLOCKED", checks_green=False)).action == "skip"


def test_audit_comment_carries_event_and_head(tmp_path: Path) -> None:
    calls: list[ArmCommand] = []
    audits: list[dict[str, str]] = []
    worker = _worker(tmp_path, calls, audit_sink=audits.append)
    worker.handle(_candidate())
    assert audits[0]["event_id"] == "evt-1"
    assert audits[0]["head_sha"] == HEAD
    assert "evt-1" in audits[0]["comment"]
    assert HEAD in audits[0]["comment"]
    assert worker.store.audits()


def test_serving_sha_reports_match_and_gap() -> None:
    same = "c" * 40
    matched = compare_serving_sha(same, same)
    assert matched["serving_matches_origin_main"] is True
    gap = compare_serving_sha(same, "d" * 40)
    assert gap["serving_sha"] == same
    assert gap["serving_matches_origin_main"] is False
    unknown = compare_serving_sha("unknown", same)
    assert unknown["serving_matches_origin_main"] is False


def test_hub_serving_status_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_GIT_SHA", "e" * 40)
    monkeypatch.setenv("ORIGIN_MAIN_SHA", "e" * 40)
    report = hub_serving_status()
    assert report["serving_sha"] == "e" * 40
    assert report["serving_matches_origin_main"] is True


def _signed(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _review_payload(**pr_over: object) -> dict[str, object]:
    pr: dict[str, object] = {
        "number": 10,
        "state": "open",
        "draft": False,
        "body": "",
        "mergeable_state": "CLEAN",
        "labels": [],
        "auto_merge": None,
        "head": {"sha": HEAD},
    }
    pr.update(pr_over)
    return {
        "action": "submitted",
        "review": {"state": "approved", "submitted_at": "2026-12-05T02:00:00Z", "body": ""},
        "pull_request": pr,
        "repository": {
            "name": "Runner_Dashboard",
            "full_name": REPO,
            "owner": {"login": "D-sorganization"},
        },
    }


def test_review_webhook_parses_and_check_suite_without_labels_does_not_arm() -> None:
    review = candidates_from_github("pull_request_review", "deliv-1", _review_payload())
    assert len(review) == 1
    assert review[0].repo == REPO
    assert review[0].head_sha == HEAD
    assert decide(review[0]).action == "arm"
    suite = candidates_from_github(
        "check_suite",
        "deliv-2",
        {
            "action": "completed",
            "check_suite": {
                "conclusion": "success",
                "head_sha": HEAD,
                "pull_requests": [{"number": 10, "head": {"sha": HEAD}}],
            },
            "repository": {"name": "Runner_Dashboard", "full_name": REPO, "owner": {"login": "D-sorganization"}},
        },
    )
    assert suite
    assert decide(suite[0]).action == "skip"
    assert candidates_from_github("pull_request", "deliv-3", {"action": "opened"}) == []


def test_webhook_signature_and_review_delegates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[ArmCommand] = []
    worker = _worker(tmp_path, calls)
    auto_arm_router.set_worker(worker)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "test-secret")
    app = FastAPI()
    app.include_router(auto_arm_router.router)
    client = TestClient(app)
    body = json.dumps(_review_payload()).encode("utf-8")
    missing = client.post("/api/coordination/github-events/auto-arm", content=body)
    assert missing.status_code == 401
    ok = client.post(
        "/api/coordination/github-events/auto-arm",
        content=body,
        headers={
            "X-Hub-Signature-256": _signed("test-secret", body),
            "X-GitHub-Event": "pull_request_review",
            "X-GitHub-Delivery": "deliv-1",
            "Content-Type": "application/json",
        },
    )
    assert ok.status_code == 202
    assert calls and calls[0].action == "arm"
    replay = client.post(
        "/api/coordination/github-events/auto-arm",
        content=body,
        headers={
            "X-Hub-Signature-256": _signed("test-secret", body),
            "X-GitHub-Event": "pull_request_review",
            "X-GitHub-Delivery": "deliv-1",
            "Content-Type": "application/json",
        },
    )
    assert replay.status_code == 202
    assert replay.json()["results"][0]["outcome"] == "duplicate"
    assert len(calls) == 1
    auto_arm_router.set_worker(None)


def test_health_impl_includes_serving_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import sys
    import time
    import types

    import health as health_mod
    from runner_control_health import reset_runner_control_health

    monkeypatch.setenv("ORIGIN_MAIN_SHA", HEAD)
    fake_server = types.SimpleNamespace(
        BOOT_TIME=time.time(),
        HOSTNAME="test-host",
        ORG="D-sorganization",
        _cache_get=lambda *_a, **_k: None,
        _cache_set=lambda *_a, **_k: None,
        _deployment_info=lambda: {"git_sha": OTHER},
        gh_api_admin=lambda _endpoint: {},
    )
    monkeypatch.setitem(sys.modules, "server", fake_server)
    monkeypatch.setattr(health_mod, "record_dashboard_health", lambda *_a: None)
    reset_runner_control_health()
    body = asyncio.run(health_mod._health_impl({"github_api": "connected", "runners_registered": 0}))
    assert body["serving_sha"] == OTHER
    assert body["origin_main_sha"] == HEAD
    assert body["serving_matches_origin_main"] is False
