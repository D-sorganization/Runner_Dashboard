"""CLI entry tests for merge shepherd hold gate (#4248)."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "backend"))
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import merge_shepherd_pass as msp  # noqa: E402


def test_main_exits_nonzero_and_skips_graphql_when_hub_holds_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MERGE_SHEPHERD_HUB_HOLDS", "required")
    monkeypatch.delenv("RUNNER_DASHBOARD_URL", raising=False)
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "github-app-token")
    _fresh_run_clock(monkeypatch)

    def _should_not_run(*_a: object, **_k: object) -> None:
        raise AssertionError("graphql must not run when holds are unavailable")

    monkeypatch.setattr(msp, "_graphql", _should_not_run)
    code = msp.main(["--repo-root", str(_REPO_ROOT), "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["armed"] == []
    assert payload["status"] == "holds_unavailable"
    assert str(payload["holds_unavailable"]).startswith("holds_unavailable:")


def _armed_page1_graphql_stdout() -> str:
    page1 = {
        "nodes": [{"number": i, "autoMergeRequest": None} for i in range(1, 101)],
        "pageInfo": {"hasNextPage": True, "endCursor": "page-1"},
    }
    payload = {
        "repository": {
            "mergeQueue": {"entries": {"totalCount": 0}},
            "armedPullRequests": page1,
            "pullRequests": {"nodes": []},
        }
    }
    return json.dumps({"data": payload})


def _graphql_runner_followup(cmd: list[str], *, followup_stdout: str) -> object:
    import subprocess

    is_followup = any(isinstance(part, str) and part.startswith("after=") for part in cmd)
    if is_followup:
        return subprocess.CompletedProcess(cmd, 0, followup_stdout, "")
    return subprocess.CompletedProcess(cmd, 0, _armed_page1_graphql_stdout(), "")


def test_graphql_fails_closed_when_armed_follow_up_page_unparseable() -> None:
    def runner(cmd: list[str]) -> object:
        return _graphql_runner_followup(cmd, followup_stdout=json.dumps({"data": []}))

    with pytest.raises(OSError, match="armed_pull_requests_pagination_incomplete"):
        msp._graphql("D-sorganization", "Runner_Dashboard", runner=runner)


def test_graphql_fails_closed_when_armed_only_on_broken_page_two() -> None:
    def runner(cmd: list[str]) -> object:
        return _graphql_runner_followup(cmd, followup_stdout=json.dumps({"data": None}))

    with pytest.raises(OSError, match="armed_pull_requests_pagination_incomplete"):
        msp._graphql("D-sorganization", "Runner_Dashboard", runner=runner)

    from coordination.merge_shepherd_pass import graphql_nodes

    undercount_payload = json.loads(_armed_page1_graphql_stdout())["data"]
    _, armed_count, _ = graphql_nodes(undercount_payload)
    assert armed_count == 0


def test_graphql_stitches_armed_when_follow_up_pages_complete() -> None:
    page2 = {
        "nodes": [{"number": i, "autoMergeRequest": {"enabledAt": "t"}} for i in range(101, 108)],
        "pageInfo": {"hasNextPage": False, "endCursor": "page-2"},
    }
    followup = json.dumps({"data": {"repository": {"armedPullRequests": page2}}})

    def runner(cmd: list[str]) -> object:
        return _graphql_runner_followup(cmd, followup_stdout=followup)

    payload = msp._graphql("D-sorganization", "Runner_Dashboard", runner=runner)
    from coordination.merge_shepherd_pass import graphql_nodes

    _, armed_count, _ = graphql_nodes(payload)
    assert armed_count == 7


def test_hub_fleet_token_does_not_fall_back_to_gh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "github-app-only")
    assert msp.hub_fleet_token_for_holds() == ""


class _HoldResponse:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def getcode(self) -> int:
        return 200

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self) -> _HoldResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _stub_hub_holds(monkeypatch: pytest.MonkeyPatch, payload: object) -> None:
    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: _HoldResponse(payload))


def test_fetch_hub_holds_rejects_mixed_valid_and_malformed_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "holds": [
            {"active": True, "kind": "schedule", "applies_to": ["repo:Runner_Dashboard"], "text": "hold PR #1"},
            "not-a-hold-dict",
        ]
    }
    _stub_hub_holds(monkeypatch, payload)
    with pytest.raises(OSError, match="hold_row_not_object"):
        msp._fetch_hub_holds("https://hub.example", "fleet-token")


def test_fetch_hub_holds_rejects_a_malformed_but_dict_row(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dict row is not an actionable row: without text it would match no PR and read
    # exactly like a verified empty hold set.
    _stub_hub_holds(monkeypatch, {"holds": [{"active": True, "kind": "schedule", "applies_to": ["*"]}]})
    with pytest.raises(OSError, match="hold_row_schema:hold_row_text"):
        msp._fetch_hub_holds("https://hub.example", "fleet-token")


class _TruncatedHoldResponse:
    def getcode(self) -> int:
        return 200

    def read(self) -> bytes:
        import http.client

        raise http.client.IncompleteRead(b'{"holds": [', 20)

    def __enter__(self) -> _TruncatedHoldResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def test_a_complete_empty_response_is_a_read_and_an_incomplete_one_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a complete, explicitly valid empty response means "no holds" (#5205)."""
    import urllib.request

    def _read(guards: list[dict[str, Any]]):
        return msp.resolve_hub_holds_policy(
            mode="required",
            dashboard_url="https://hub.example",
            token="tok",
            fetch_holds=msp._fetch_hub_holds,
            sleep=lambda _seconds: None,
            backoff_sec=(0.0,),
            guards=guards,
        )

    # Complete and explicitly empty: a read, with a 0-row receipt that says so.
    _stub_hub_holds(monkeypatch, {"holds": [], "path": ""})
    guards: list[dict[str, Any]] = []
    assert _read(guards) == ([], None)

    # An empty list under an unrecognised envelope is not an explicitly valid
    # response: it is unavailable, never a verified empty hold set.
    _stub_hub_holds(monkeypatch, {"holds": [], "path": 5})
    guards = []
    holds, err = _read(guards)
    assert holds == [] and err is not None and "holds_envelope_path" in err

    # A truncated body is unavailable too, and the receipt still cites what arrived.
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: _TruncatedHoldResponse())
    guards = []
    holds, err = _read(guards)
    assert holds == [] and err is not None and "incomplete_read" in err

    # What a read of nothing is not: a missing key is unavailable and citable.
    _stub_hub_holds(monkeypatch, {"path": ""})
    guards = []
    holds, err = _read(guards)
    assert holds == [] and err is not None and "holds_envelope_missing_holds" in err
    assert guards[-2]["received"] == "object(fields=1, holds=absent, path=str)"

    # Three distinct states, never collapsed: read, unavailable, proven disabled.
    from coordination.merge_shepherd_pass import (
        HOLDS_STATE_DISABLED,
        HOLDS_STATE_READ,
        HOLDS_STATE_UNAVAILABLE,
        holds_read_state,
    )

    assert holds_read_state(guards) == HOLDS_STATE_UNAVAILABLE
    read_guards: list[dict[str, Any]] = []
    _stub_hub_holds(monkeypatch, {"holds": [], "path": ""})
    _read(read_guards)
    assert holds_read_state(read_guards) == HOLDS_STATE_READ
    disabled: list[dict[str, Any]] = []
    assert msp.resolve_hub_holds_policy(mode="off", dashboard_url="", token="", guards=disabled) == ([], None)
    assert holds_read_state(disabled) == HOLDS_STATE_DISABLED


class _RawHoldResponse:
    """A hub response with an exact body, including one that is not valid JSON."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def getcode(self) -> int:
        return 200

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _RawHoldResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _read_hub_holds(
    monkeypatch: pytest.MonkeyPatch, *, max_attempts: int = 3
) -> tuple[list[dict[str, Any]], str | None, list[dict[str, Any]]]:
    guards: list[dict[str, Any]] = []
    holds, err = msp.resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=msp._fetch_hub_holds,
        max_attempts=max_attempts,
        backoff_sec=(0.0,),
        sleep=lambda _seconds: None,
        guards=guards,
    )
    return holds, err, guards


@pytest.mark.parametrize("raw", [b'{"holds": [', b"\xff\xfe\x00"], ids=["not-json", "not-utf8"])
def test_a_complete_wrong_body_is_not_retried(monkeypatch: pytest.MonkeyPatch, raw: bytes) -> None:
    """Only a confirmed truncation is retryable; a complete wrong body is not (#5205)."""
    import urllib.request

    reads: list[bytes] = []

    def _urlopen(*_args: object, **_kwargs: object) -> _RawHoldResponse:
        reads.append(raw)
        return _RawHoldResponse(raw)

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    holds, err, guards = _read_hub_holds(monkeypatch)

    assert holds == []
    assert err is not None and "holds_unavailable" in err
    assert len(reads) == 1, "a complete body of the wrong shape is the record's fault, not the transport's"
    unparseable = [record for record in guards if record["status"] == "unparseable"]
    assert len(unparseable) == 1
    assert unparseable[0]["received"] == f"bytes(len={len(raw)})"


def test_a_truncated_body_is_still_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request

    reads: list[int] = []

    def _urlopen(*_args: object, **_kwargs: object) -> _TruncatedHoldResponse:
        reads.append(1)
        return _TruncatedHoldResponse()

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    holds, err, _guards = _read_hub_holds(monkeypatch)

    assert holds == [] and err is not None and "incomplete_read" in err
    assert len(reads) == 3, "a body cut short mid-read is a transport fault a retry can cure"


def test_received_citation_names_shape_never_body_content() -> None:
    from coordination.merge_shepherd_pass import HoldsEnvelopeError

    secret_looking = {"path": "", "secret": "hunter2"}  # pragma: allowlist secret
    wrong_shape = HoldsEnvelopeError("holds_envelope_missing_holds", secret_looking)
    assert wrong_shape.received == "object(fields=2, holds=absent, path=str)"
    for raw in ("secret", "hunter2", "keys="):
        assert raw not in wrong_shape.received
    assert HoldsEnvelopeError("holds_envelope_not_json", b'{"holds": [').received == "bytes(len=11)"


def test_a_url_error_never_echoes_the_url_credential_or_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transport failure is cited by a typed reason, never by urllib's URL text (#5205)."""
    import urllib.error
    import urllib.request

    secret_url = "https://svc-user:s3cr3t@hub.example/api?access_token=abc123"  # pragma: allowlist secret

    def _urlopen(*_args: object, **_kwargs: object) -> object:
        raise urllib.error.URLError(f"<urlopen error {secret_url}>")

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    guards: list[dict[str, Any]] = []
    holds, err = msp.resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=msp._fetch_hub_holds,
        max_attempts=1,
        backoff_sec=(0.0,),
        sleep=lambda _seconds: None,
        guards=guards,
    )

    assert holds == [] and err is not None
    blob = json.dumps({"err": err, "guards": guards})
    for raw in ("svc-user", "s3cr3t", "access_token", "abc123", "hub.example"):
        assert raw not in blob


def test_an_unknown_mode_value_is_refused_without_being_echoed() -> None:
    """The refusal is a fixed code: the mode string is caller input, not a citation (#5205)."""
    calls: list[str] = []
    guards: list[dict[str, Any]] = []

    def _fetch(url: str, _token: str) -> list[dict[str, Any]]:
        calls.append(url)
        return []

    mode = "hunter2-secret-spelling"
    holds, err = msp.resolve_hub_holds_policy(
        mode=mode,
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_fetch,
        guards=guards,
    )

    assert holds == [] and calls == []
    assert err == "holds_unavailable:unknown_mode"
    blob = json.dumps({"err": err, "guards": guards})
    assert mode not in blob and "hunter2" not in blob


def _planned_actions_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    *,
    mode: str,
) -> tuple[int, dict[str, Any], list[str], list[str]]:
    """Run ``main`` live with one planned arm; return the executor calls it made."""
    from coordination.merge_shepherd_pass import PassSummary

    summary = PassSummary()
    summary.armed = [
        {
            "repo": "D-sorganization/Runner_Dashboard",
            "pr": 42,
            "head_sha": "abc1234",
            "dry_run": False,
            "strategy": "squash",
        }
    ]
    monkeypatch.setattr(msp, "run_merge_shepherd_pass", lambda **_kw: summary)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kw: ([], None))
    monkeypatch.setattr(msp, "resolve_live_arming", lambda **_kw: True)
    monkeypatch.setenv("MERGE_SHEPHERD_HUB_HOLDS", mode)
    monkeypatch.delenv("MERGE_SHEPHERD_ADMISSION_STATE", raising=False)
    monkeypatch.delenv("RUNNER_TOOL_CACHE", raising=False)
    _fresh_run_clock(monkeypatch)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "step_summary.md"))
    arms: list[str] = []
    disarms: list[str] = []
    monkeypatch.setattr(msp, "_arm_via_guard", lambda *_a, **_k: arms.append("arm") or {"exit_code": 0, "armed": True})
    monkeypatch.setattr(
        msp, "_disarm_via_guard", lambda *_a, **_k: disarms.append("disarm") or {"exit_code": 0, "disarmed": True}
    )
    code = msp.main(["--repo-root", str(tmp_path), "--json"])
    return code, json.loads(capsys.readouterr().out), arms, disarms


@pytest.mark.parametrize("mode", ["tolerant", "", "off", "false", "0"])
def test_live_arming_is_limited_to_the_required_holds_mode(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    mode: str,
) -> None:
    """Only the fail-closed read may execute: a pass that skipped holds stays dry (#5205)."""
    _code, payload, arms, disarms = _planned_actions_main(monkeypatch, capsys, tmp_path, mode=mode)

    assert arms == [] and disarms == [], "a mode that does not require a hold read must not execute"
    assert payload["live"] is False
    assert payload["executed"] == [] and payload["executed_disarms"] == []
    live_gate = [row for row in payload["guards"] if row["guard"] == "live_gate"]
    assert [row["status"] for row in live_gate] == ["dry_run_only"]


def test_required_holds_mode_still_executes_exactly_one_action(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Negative control: the required path is not pinned shut by the mode gate (#5205)."""
    _code, payload, arms, disarms = _planned_actions_main(monkeypatch, capsys, tmp_path, mode="required")

    assert arms == ["arm"] and disarms == []
    assert payload["live"] is True
    assert [row for row in payload["guards"] if row["guard"] == "live_gate"] == []
    actions = [row for row in payload["guards"] if row["guard"] == "actions"]
    assert len(actions) == 1 and actions[0]["armed"] == 1


@pytest.mark.parametrize("mode", ["tolerent", "optional", "yes"])
def test_an_unknown_hub_holds_mode_is_refused_not_read_as_tolerant(mode: str) -> None:
    """Only a named mode is honoured: a typo must not silently disable holds (#5205)."""
    calls: list[str] = []
    guards: list[dict[str, Any]] = []

    def _fetch(url: str, _token: str) -> list[dict[str, Any]]:
        calls.append(url)
        return []

    holds, err = msp.resolve_hub_holds_policy(
        mode=mode,
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_fetch,
        guards=guards,
    )

    assert holds == [] and calls == [], "an unknown mode never reads the hub or scans"
    assert err == "holds_unavailable:unknown_mode"
    assert mode not in json.dumps({"err": err, "guards": guards})
    terminals = [
        record
        for record in guards
        if record["guard"] == "holds_read" and record["status"] in {"ok", "snapshot", "holds_unavailable", "disabled"}
    ]
    assert len(terminals) == 1 and terminals[0]["status"] == "holds_unavailable"


def test_the_named_tolerant_mode_still_tolerates_a_failure() -> None:
    from coordination.merge_shepherd_pass import resolve_hub_holds_policy

    def _boom(_url: str, _token: str) -> list[dict[str, Any]]:
        raise OSError("timeout")

    guards: list[dict[str, Any]] = []
    holds, err = resolve_hub_holds_policy(
        mode="tolerant",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_boom,
        sleep=lambda _seconds: None,
        guards=guards,
    )
    assert holds == [] and err is None
    assert guards[-1]["status"] == "holds_unavailable" and guards[-1].get("required") is False


@pytest.mark.parametrize("mode", ["", "off", "false", "0"])
def test_disabled_mode_aliases_stay_disabled(mode: str) -> None:
    guards: list[dict[str, Any]] = []
    assert msp.resolve_hub_holds_policy(mode=mode, dashboard_url="", token="", guards=guards) == ([], None)
    assert guards[-1]["status"] == "disabled"


def test_resolve_hub_holds_fail_closed_on_malformed_hold_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def _bad_fetch(_url: str, _token: str) -> list[dict[str, str]]:
        from coordination.merge_shepherd_pass import HoldRowSchemaError

        raise HoldRowSchemaError("unparseable:hold_row_schema:hold_row_text:index=0")

    from coordination.merge_shepherd_pass import resolve_hub_holds_policy

    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="fleet-token",
        fetch_holds=_bad_fetch,
    )
    assert holds == []
    assert err == "holds_unavailable:unreachable:unparseable:hold_row_schema:hold_row_text:index=0"


def test_resolve_hub_holds_does_not_retry_a_malformed_but_dict_row() -> None:
    calls = 0

    def _bad_fetch(_url: str, _token: str) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        return [{"active": True, "kind": "schedule", "applies_to": ["*"]}]

    from coordination.merge_shepherd_pass import resolve_hub_holds_policy

    guards: list[dict[str, object]] = []
    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="fleet-token",
        fetch_holds=_bad_fetch,
        sleep=lambda _seconds: pytest.fail("a schema error must not back off and retry"),
        guards=guards,
    )
    assert calls == 1
    assert holds == []
    assert err is not None and "unparseable:hold_row_schema:hold_row_text" in err
    assert [row["status"] for row in guards if row["guard"] == "holds_read"] == ["unparseable", "holds_unavailable"]


# stderr of `gh api graphql` in scheduled run 43363423325 (2026-11-13) for a repo the
# App token could not read: one denial line per open PR node, exit code 1.
_REAL_ACCESS_DENIED_STDERR = "gh: Resource not accessible by integration\n" + (
    "Resource not accessible by integration\n" * 11
)
_EMPTY_REPO_STDOUT = json.dumps(
    {
        "data": {
            "repository": {
                "mergeQueue": {"entries": {"totalCount": 0}},
                "armedPullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                "pullRequests": {"nodes": []},
            }
        }
    }
)


def _fresh_run_clock(monkeypatch: pytest.MonkeyPatch, *, minutes: float = 1.0) -> None:
    """Give ``main`` a known, fresh run clock so the eligibility gate passes (#5205).

    Eligibility now requires a trusted clock, so a test that wants the pass to do work
    must supply one rather than rely on the absence of a run id. The explicit operator
    override is the production seam, and it works whichever module object runs ``main``.
    """
    monkeypatch.setenv("MERGE_SHEPHERD_ENQUEUED_AT", msp.utc_stamp(datetime.now(UTC) - timedelta(minutes=minutes)))


def _run_main_with_gh_failures(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    failures: dict[str, str],
) -> tuple[int, dict[str, object], str]:
    """Run ``main`` with ``gh`` stubbed: repos named in ``failures`` exit 1 with that stderr."""
    import subprocess

    def runner(cmd: list[str]) -> object:
        name = next(part.removeprefix("name=") for part in cmd if part.startswith("name="))
        if name in failures:
            return subprocess.CompletedProcess(cmd, 1, "", failures[name])
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    real_graphql = msp._graphql
    step_summary = tmp_path / "step_summary.md"
    _fresh_run_clock(monkeypatch)
    monkeypatch.setattr(msp, "_graphql", lambda o, n, **kw: real_graphql(o, n, runner=runner))
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **_k: None)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    monkeypatch.delenv("MERGE_SHEPHERD_LIVE", raising=False)
    code = msp.main(["--repo-root", str(tmp_path), "--json"])
    return code, json.loads(capsys.readouterr().out), step_summary.read_text(encoding="utf-8")


def test_main_exits_partial_and_reports_repo_the_token_cannot_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, payload, step_summary = _run_main_with_gh_failures(
        monkeypatch, capsys, tmp_path, {"Tools_Private": _REAL_ACCESS_DENIED_STDERR}
    )

    # An unscanned repo is partial coverage, never silently green.
    assert code == msp.EXIT_PARTIAL_COVERAGE == 3
    assert payload["errors"] == []
    assert [row["repo"] for row in payload["inaccessible_repos"]] == ["D-sorganization/Tools_Private"]
    assert len(payload["repos"]) == 6
    assert "Skipped 1 inaccessible repo(s): D-sorganization/Tools_Private" in step_summary


@pytest.mark.parametrize("pilot_snapshot_available", [False, True])
def test_main_posts_one_heartbeat_to_the_hub_independent_of_the_pilot_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    pilot_snapshot_available: bool,
) -> None:
    monkeypatch.delenv("ISA18_PILOT_REPOS", raising=False)
    monkeypatch.setenv("RUNNER_DASHBOARD_URL", "https://hub.test")
    monkeypatch.setenv("HUB_FLEET_TOKEN", "fleet-token")
    failures = {} if pilot_snapshot_available else {"UpstreamDrift": _REAL_ACCESS_DENIED_STDERR}
    posted: list[dict[str, object]] = []
    monkeypatch.setattr(msp, "_post_isa18_event", posted.append)

    from staff import isa18_abnormal_alarms as isa18_mod

    def _no_local_controller(*_a: object, **_k: object) -> None:
        raise AssertionError("the shepherd job must not evaluate alarms in its own process")

    monkeypatch.setattr(isa18_mod, "default_controller", _no_local_controller)
    code, _, _ = _run_main_with_gh_failures(monkeypatch, capsys, tmp_path, failures)
    # Unreadable UpstreamDrift is partial coverage (3); a full sweep is 0.
    assert code == (0 if pilot_snapshot_available else msp.EXIT_PARTIAL_COVERAGE)
    events = [str(row["event"]) for row in posted]
    assert events.count("heartbeat") == 1
    assert events[0] == "heartbeat"  # recorded before any repository scan
    if not pilot_snapshot_available:
        assert events == ["heartbeat"]  # an unreadable pilot snapshot cannot add sweeps


def test_isa18_observer_posts_compact_facts_only_for_the_pilot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ISA18_PILOT_REPOS", raising=False)
    posted: list[dict[str, object]] = []
    monkeypatch.setattr(msp, "_post_isa18_event", posted.append)
    node = {
        "number": 11,
        "state": "OPEN",
        "isDraft": False,
        "title": "ready",
        "mergeable": "MERGEABLE",
        "headRefOid": "head",
        "labels": {"nodes": []},
        "mergeQueueEntry": None,
        "reviewDecision": "APPROVED",
        "reviews": {"nodes": [{"state": "APPROVED", "commit": {"oid": "head"}}]},
        "commits": {
            "nodes": [{"commit": {"committedDate": "2026-12-01T00:00:00Z", "statusCheckRollup": {"state": "SUCCESS"}}}]
        },
        "timelineItems": {"nodes": []},
    }

    msp._isa18_observer("D-sorganization/UpstreamDrift", 0, [node])
    assert len(posted) == 1
    payload = posted[0]
    assert payload["event"] == "repo_sweep" and payload["repo"] == "D-sorganization/UpstreamDrift"
    assert payload["queue_depth"] == 0
    assert payload["pulls"] == [
        {
            "number": 11,
            "eligible_unheld": True,
            "stale_changes_requested_sole": False,
            "manual_hold": False,
            "manual_dequeue": False,
            "bounce_limit": False,
        }
    ]
    from datetime import datetime

    assert datetime.fromisoformat(str(payload["observed_at"])).tzinfo is not None

    msp._isa18_observer("D-sorganization/Runner_Dashboard", 0, [node])
    assert len(posted) == 1  # outside the pilot: nothing is posted


def test_post_isa18_event_needs_hub_config_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error
    import urllib.request

    monkeypatch.delenv("RUNNER_DASHBOARD_URL", raising=False)
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    calls: list[urllib.request.Request] = []

    class _Resp:
        def __init__(self, req: urllib.request.Request, **_kw: object) -> None:
            calls.append(req)

        def getcode(self) -> int:
            return 202

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    monkeypatch.setattr(urllib.request, "urlopen", _Resp)
    msp._post_isa18_event({"event": "heartbeat"})
    assert calls == []

    monkeypatch.setenv("RUNNER_DASHBOARD_URL", "https://hub.test")
    monkeypatch.setenv("HUB_FLEET_TOKEN", "fleet-token")
    msp._post_isa18_event({"event": "heartbeat"})
    assert len(calls) == 1
    req = calls[0]
    assert req.full_url == "https://hub.test/api/v1/staff/isa18/sweep"
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer fleet-token"
    assert req.get_header("X-requested-with") == "XMLHttpRequest"
    import json as _json

    assert _json.loads(req.data.decode("utf-8")) == {"event": "heartbeat"}

    def boom(*_a: object, **_k: object) -> None:
        raise urllib.error.URLError("hub down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    msp._post_isa18_event({"event": "heartbeat"})  # must swallow, never break the pass

    def http_500(*_a: object, **_k: object) -> None:
        raise urllib.error.HTTPError("https://hub.test", 500, "hub busy", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", http_500)
    msp._post_isa18_event({"event": "heartbeat"})


def test_isa18_observer_survives_a_broken_http_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ISA18_PILOT_REPOS", raising=False)

    def boom(_payload: dict[str, object]) -> None:
        raise RuntimeError("hub unreachable")

    monkeypatch.setattr(msp, "_post_isa18_event", boom)
    msp._isa18_observer("D-sorganization/UpstreamDrift", 0, [])  # must not raise
    msp._record_isa18_heartbeat()  # must not raise


def test_main_exits_nonzero_on_real_graphql_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, payload, _ = _run_main_with_gh_failures(
        monkeypatch,
        capsys,
        tmp_path,
        {
            "Tools_Private": _REAL_ACCESS_DENIED_STDERR,
            "AffineDrift": "gh: HTTP 401: Bad credentials (https://api.github.com/graphql)\n",
        },
    )

    assert code == 1
    assert payload["errors"] == [
        "D-sorganization/AffineDrift: gh: HTTP 401: Bad credentials (https://api.github.com/graphql)"
    ]
    assert [row["repo"] for row in payload["inaccessible_repos"]] == ["D-sorganization/Tools_Private"]


def test_main_exits_nonzero_when_every_repo_is_inaccessible(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from coordination.merge_shepherd_pass import SHEPHERD_REPOS

    failures = {full.split("/", 1)[1]: _REAL_ACCESS_DENIED_STDERR for full in SHEPHERD_REPOS}
    code, payload, _ = _run_main_with_gh_failures(monkeypatch, capsys, tmp_path, failures)

    assert code == 1
    assert payload["errors"] == [f"all_repos_inaccessible:{len(SHEPHERD_REPOS)}"]


def test_main_exits_nonzero_when_arm_fails_silent_green_prevention(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from coordination.merge_shepherd_pass import PassSummary

    import scripts.merge_shepherd_pass as msp

    summary = PassSummary()
    summary.armed = [{"repo": "D-sorganization/Runner_Dashboard", "pr": 42, "head_sha": "abc1234", "dry_run": False}]

    _fresh_run_clock(monkeypatch)
    monkeypatch.setattr(msp, "run_merge_shepherd_pass", lambda **kw: summary)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_live_arming", lambda **kw: True)
    # Simulate arm via guard failing (exit_code=1, armed=False, e.g. 403)
    monkeypatch.setattr(
        msp,
        "_arm_via_guard",
        lambda repo, pr, **kw: {"exit_code": 1, "armed": False, "error": "GraphQL 403"},
    )

    code = msp.main(["--json"])
    assert code == 1


@pytest.mark.parametrize("refresh_failures", [0, 2, 3])
def test_graphql_fetches_older_comment_page_before_evaluation(monkeypatch, refresh_failures):
    def page(ids, previous=False):
        return {
            "totalCount": 12,
            "nodes": [{"id": str(i)} for i in ids],
            "pageInfo": {"hasPreviousPage": previous, "hasNextPage": False, "startCursor": "older"},
        }

    node = {"number": 4807, "comments": page(range(2, 12), True)}
    monkeypatch.setattr(
        msp,
        "_read_open_pr_pages",
        lambda *a, **k: (
            [{"nodes": [node], "pageInfo": {"hasNextPage": False}}],
            {"armedPullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}}},
        ),
    )
    calls = []

    def runner(cmd):
        import subprocess

        calls.append(cmd)
        if len(calls) <= refresh_failures:
            return subprocess.CompletedProcess(cmd, 1, "", "gh_app_credential: required App token refresh failed")
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"data": {"repository": {"pullRequest": {"comments": page(range(2))}}}}), ""
        )

    delays = []
    payload = msp._graphql("D-sorganization", "Runner_Dashboard", runner=runner, sleep=delays.append)
    incomplete = refresh_failures == 3
    assert bool(payload.get("incomplete_pr_reads")) is incomplete
    assert delays == ([1, 2] if refresh_failures else [])
    comments = payload["repository"]["pullRequests"]["nodes"][0]["comments"]
    assert len(comments["nodes"]) == (10 if incomplete else 12)
    assert len(calls) == min(3, refresh_failures + 1)
    assert "number=4807" in calls[0]
    assert "after=older" in calls[0]


def test_scan_retries_app_refresh_with_exponential_backoff() -> None:
    import subprocess

    delays = []

    def runner(cmd):
        if len(delays) < 2:
            return subprocess.CompletedProcess(cmd, 1, "", "gh_app_credential: required App token refresh failed")
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    msp._graphql("D-sorganization", "UpstreamDrift", runner=runner, sleep=delays.append)
    assert delays == [1, 2]


def test_slow_repo_times_out_and_the_next_repo_is_scanned(monkeypatch, tmp_path, capsys) -> None:
    import subprocess

    clock = [0.0]
    timeouts = []

    def run(cmd, *, timeout, **kwargs):
        timeouts.append(timeout)
        if "name=UpstreamDrift" in cmd:
            clock[0] += timeout
            raise OSError("GitHub command timed out")
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msp, "REPO_TIMEOUT_SEC", 5, raising=False)
    monkeypatch.setattr(msp, "_run_command", run)
    _fresh_run_clock(monkeypatch)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **kw: None)

    # Budget-partial only: other repos scanned, but partial coverage is never
    # silently green -> distinct EXIT_PARTIAL_COVERAGE (3), not 0 or hard-failure 1.
    assert msp.main(["--repo-root", str(tmp_path), "--json", "--dry-run"]) == msp.EXIT_PARTIAL_COVERAGE == 3
    rows = {row["repo"].split("/")[1]: row for row in json.loads(capsys.readouterr().out)["scan_ledger"]}
    assert rows["UpstreamDrift"]["scan_complete"] is False
    assert rows["UpstreamDrift"]["reason"] == "repo_scan_budget_exhausted"
    assert rows["AffineDrift"]["scan_complete"] is True
    assert max(timeouts) == 5


def test_main_does_not_probe_run_age_from_ambient_ci_env(monkeypatch, tmp_path, capsys) -> None:
    import subprocess

    monkeypatch.setenv("GITHUB_REPOSITORY", "D-sorganization/Runner_Dashboard")
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.delenv("MERGE_SHEPHERD_ENQUEUED_AT", raising=False)
    monkeypatch.delenv("MERGE_SHEPHERD_RUN_AGE_GUARD", raising=False)
    calls = []

    def run(cmd, *, timeout, **kwargs):
        calls.append(list(cmd))
        assert "actions/runs" not in " ".join(cmd)
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    monkeypatch.setattr(msp, "_run_command", run)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **kw: None)

    # Ambient GITHUB_* alone is not a clock: no Actions API probe happens, and the
    # missing clock is now refused instead of being treated as "probably fresh".
    assert msp.main(["--repo-root", str(tmp_path), "--json", "--dry-run"]) == msp.EXIT_CLOCK_UNAVAILABLE == 5
    assert calls == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "clock_unknown"
    assert payload["run_age"]["source"] == "unknown"
    assert payload["run_age"]["unknown_reason"] == "guard_disabled"
    assert payload["run_age"]["queue_wait_is_upper_bound"] is False


def test_main_scans_with_a_known_fresh_clock_and_never_probes_the_api(monkeypatch, tmp_path, capsys) -> None:
    import subprocess

    monkeypatch.setenv("GITHUB_REPOSITORY", "D-sorganization/Runner_Dashboard")
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setenv("MERGE_SHEPHERD_ENQUEUED_AT", "2026-12-21T05:59:00Z")
    monkeypatch.setattr(msp, "observed_at", lambda: datetime(2026, 12, 21, 6, 0, tzinfo=UTC))
    calls: list[list[str]] = []

    def run(cmd, *, timeout, **kwargs):
        calls.append(list(cmd))
        assert "actions/runs" not in " ".join(cmd), "the explicit override must not hit the API"
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    monkeypatch.setattr(msp, "_run_command", run)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **kw: None)

    assert msp.main(["--repo-root", str(tmp_path), "--json", "--dry-run"]) == msp.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["run_age"]["eligible"] is True
    assert payload["run_age"]["minutes"] == 1.0
    assert payload["run_age"]["source"] == "env"
    guard = next(record for record in payload["guards"] if record["guard"] == "run_age_clock")
    assert guard["status"] == "eligible"
    assert calls  # the repo scan itself did run


def test_repo_scan_budget_is_renewed_once_when_the_fleet_budget_allows(monkeypatch) -> None:
    """Run 48751229943 cut two repos at 90 s with ~370 s of the fleet budget unused."""
    clock = [0.0]
    calls = []

    def graphql(owner, name, *, runner, sleep):
        calls.append(name)
        if len(calls) == 1:
            clock[0] = msp.REPO_TIMEOUT_SEC
            raise OSError("repo_scan_budget_exhausted")
        return {"repository": {"pullRequests": {"nodes": []}}}

    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msp, "_graphql", graphql)

    budget = msp.ScanBudget(660.0)
    assert budget.fetch("D-sorganization", "UpstreamDrift") == {"repository": {"pullRequests": {"nodes": []}}}
    assert calls == ["UpstreamDrift", "UpstreamDrift"]


def test_repo_scan_budget_is_not_renewed_when_the_fleet_budget_is_nearly_spent(monkeypatch) -> None:
    clock = [0.0]
    calls = []

    def graphql(owner, name, *, runner, sleep):
        calls.append(name)
        clock[0] = msp.REPO_TIMEOUT_SEC
        raise OSError("repo_scan_budget_exhausted")

    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msp, "_graphql", graphql)

    budget = msp.ScanBudget(2 * msp.REPO_TIMEOUT_SEC - 1)
    with pytest.raises(OSError, match="repo_scan_budget_exhausted"):
        budget.fetch("D-sorganization", "UpstreamDrift")
    assert calls == ["UpstreamDrift"]


def test_repo_scan_budget_is_renewed_only_once_per_repo(monkeypatch) -> None:
    clock = [0.0]
    calls = []

    def graphql(owner, name, *, runner, sleep):
        calls.append(name)
        clock[0] += msp.REPO_TIMEOUT_SEC
        raise OSError("repo_scan_budget_exhausted")

    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msp, "_graphql", graphql)

    budget = msp.ScanBudget(660.0)
    with pytest.raises(OSError, match="repo_scan_budget_exhausted"):
        budget.fetch("D-sorganization", "UpstreamDrift")
    assert calls == ["UpstreamDrift", "UpstreamDrift"]


def test_repo_scan_budget_does_not_retry_a_real_fetch_error(monkeypatch) -> None:
    calls = []

    def graphql(owner, name, *, runner, sleep):
        calls.append(name)
        raise OSError("gh: HTTP 401: Bad credentials")

    monkeypatch.setattr(msp.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(msp, "_graphql", graphql)

    budget = msp.ScanBudget(660.0)
    with pytest.raises(OSError, match="Bad credentials"):
        budget.fetch("D-sorganization", "UpstreamDrift")
    assert calls == ["UpstreamDrift"]


def test_last_complete_pass_survives_a_later_failed_scan(monkeypatch, tmp_path, capsys) -> None:
    history = tmp_path / "history.json"
    args = ["--repo-root", str(tmp_path), "--json", "--dry-run", "--scan-history", str(history)]
    _fresh_run_clock(monkeypatch)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **kw: None)
    monkeypatch.setattr(msp, "_graphql", lambda *args, **kw: json.loads(_EMPTY_REPO_STDOUT)["data"])

    assert msp.main(args) == 0
    baseline = json.loads(capsys.readouterr().out)["scan_ledger"]
    previous = next(row for row in baseline if row["repo"].endswith("/UpstreamDrift"))
    assert previous["scan_complete"] is True
    assert previous["last_complete_pass_utc"].endswith("Z")

    def fetch(_owner, name, **kwargs):
        if name == "UpstreamDrift":
            raise OSError("gh: HTTP 401: Bad credentials")
        return json.loads(_EMPTY_REPO_STDOUT)["data"]

    monkeypatch.setattr(msp, "_graphql", fetch)
    assert msp.main(args) == 1
    rows = json.loads(capsys.readouterr().out)["scan_ledger"]
    failed = next(row for row in rows if row["repo"] == previous["repo"])
    assert failed["scan_complete"] is False
    assert failed["last_complete_pass_utc"] == previous["last_complete_pass_utc"]


def test_repo_timeout_scales_with_open_pr_count_and_stays_inside_scan_budget() -> None:
    assert msp.repo_timeout_for_open_prs(0) == msp.REPO_TIMEOUT_SEC
    assert msp.repo_timeout_for_open_prs(10) == msp.REPO_TIMEOUT_SEC
    assert msp.repo_timeout_for_open_prs(50) > msp.repo_timeout_for_open_prs(10)
    assert msp.repo_timeout_for_open_prs(50) == 250
    assert msp.repo_timeout_for_open_prs(10_000) == msp.REPO_MAX_TIMEOUT_SEC
    assert msp.REPO_MAX_TIMEOUT_SEC < msp.SCAN_TIMEOUT_SEC < msp.PASS_TIMEOUT_SEC < 18 * 60
    with pytest.raises(ValueError, match="open_pr_count"):
        msp.repo_timeout_for_open_prs(-1)


def test_scan_budget_window_grows_when_run_reveals_open_pr_count(monkeypatch) -> None:
    import subprocess

    clock = [100.0]
    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    stdout = json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequests": {
                        "totalCount": 50,
                        "nodes": [{}],
                        "pageInfo": {"hasNextPage": True, "endCursor": "c"},
                    }
                }
            }
        }
    )
    monkeypatch.setattr(msp, "_run_command", lambda cmd, timeout: subprocess.CompletedProcess(cmd, 0, stdout, ""))
    budget = msp.ScanBudget(100.0 + msp.SCAN_TIMEOUT_SEC)
    budget.begin_repo("UpstreamDrift")
    budget.run(["gh", "api", "graphql"])
    assert budget.repo_deadline == 100.0 + msp.repo_timeout_for_open_prs(50)


def test_scan_budget_renews_beyond_one_window_for_a_large_repo(monkeypatch) -> None:
    clock = [0.0]
    calls: list[str] = []

    def graphql(owner, name, *, runner, sleep):
        calls.append(name)
        if len(calls) <= 2:
            clock[0] += msp.REPO_TIMEOUT_SEC
            raise OSError("repo_scan_budget_exhausted")
        return {"repository": {"pullRequests": {"nodes": []}}}

    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msp, "_graphql", graphql)
    budget = msp.ScanBudget(660.0)
    budget.begin_repo("UpstreamDrift", open_pr_count=50)
    assert budget.fetch("D-sorganization", "UpstreamDrift") == {"repository": {"pullRequests": {"nodes": []}}}
    assert calls == ["UpstreamDrift"] * 3


def test_main_exits_partial_when_only_a_budget_partial_scan_failed(monkeypatch, tmp_path, capsys) -> None:
    import subprocess

    clock = [0.0]

    def run(cmd, *, timeout, **kwargs):
        if "name=UpstreamDrift" in cmd:
            clock[0] += timeout
            raise OSError("GitHub command timed out")
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msp, "REPO_TIMEOUT_SEC", 5, raising=False)
    monkeypatch.setattr(msp, "_run_command", run)
    _fresh_run_clock(monkeypatch)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **kw: None)

    assert msp.main(["--repo-root", str(tmp_path), "--json", "--dry-run"]) == msp.EXIT_PARTIAL_COVERAGE == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["coverage_status"] == "partial"
    assert any("repo_scan_budget_exhausted" in e for e in payload["errors"])
    rows = {row["repo"].split("/")[1]: row for row in payload["scan_ledger"]}
    assert rows["UpstreamDrift"]["scan_complete"] is False
    assert rows["AffineDrift"]["scan_complete"] is True


def test_scan_budget_renewal_never_starves_later_repos(monkeypatch) -> None:
    """Renewal with ~100 s of fleet budget left must reserve a full base window.

    Regression: the old renewal granted ``now + REPO_TIMEOUT_SEC`` beyond the
    weighted cap, leaving only ~10 s of fleet budget for every later repo.
    """
    clock = [0.0]
    calls: list[str] = []

    def graphql(owner, name, *, runner, sleep):
        calls.append(name)
        if len(calls) == 1:
            clock[0] = msp.REPO_TIMEOUT_SEC
            raise OSError("repo_scan_budget_exhausted")
        return {"repository": {"pullRequests": {"nodes": []}}}

    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msp, "_graphql", graphql)
    fleet_deadline = msp.REPO_TIMEOUT_SEC + 100.0
    budget = msp.ScanBudget(fleet_deadline)
    assert budget.fetch("D-sorganization", "UpstreamDrift") == {"repository": {"pullRequests": {"nodes": []}}}
    assert calls == ["UpstreamDrift", "UpstreamDrift"]
    assert budget.deadline - budget.repo_deadline >= msp.REPO_TIMEOUT_SEC
    assert budget.repo_deadline <= budget._repo_started + budget._cap_sec()


def test_scan_budget_escalates_after_consecutive_cuts_of_the_same_repo(monkeypatch) -> None:
    clock = [0.0]
    calls: list[str] = []

    def graphql(owner, name, *, runner, sleep):
        calls.append(name)
        clock[0] += msp.REPO_TIMEOUT_SEC
        raise OSError("repo_scan_budget_exhausted")

    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(msp, "_graphql", graphql)
    budget = msp.ScanBudget(10_000.0)
    budget.begin_repo("UpstreamDrift", open_pr_count=50)
    with pytest.raises(OSError, match="consecutive_cuts"):
        budget.fetch("D-sorganization", "UpstreamDrift")
    assert calls == ["UpstreamDrift"] * msp.REPO_CONSECUTIVE_CUT_LIMIT


def test_scan_budget_base_window_stays_usable_in_the_final_reserve(monkeypatch) -> None:
    """A repo starting with < REPO_TIMEOUT_SEC of fleet budget left keeps the remainder.

    Regression (#5170 review): capping every window at ``deadline - REPO_TIMEOUT_SEC``
    gave a repo that started at t=580 of a 660 s budget a deadline already in the
    past, so the effective fleet budget shrank to 570 s.
    """
    clock = [580.0]
    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    budget = msp.ScanBudget(660.0)
    budget.begin_repo("Small")
    assert budget.repo_deadline == 660.0
    assert budget.check() == pytest.approx(80.0)
    budget.begin_repo("Known", open_pr_count=50)
    assert budget.repo_deadline == 660.0


def test_scan_budget_reserve_still_caps_stretched_windows(monkeypatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(msp.time, "monotonic", lambda: clock[0])
    budget = msp.ScanBudget(300.0)
    budget.begin_repo("UpstreamDrift", open_pr_count=50)
    assert budget.repo_deadline == 300.0 - msp.REPO_TIMEOUT_SEC


def test_open_pr_count_rejects_boolean_total_count() -> None:
    stdout = json.dumps({"data": {"repository": {"pullRequests": {"totalCount": True}}}})
    assert msp._open_pr_count_from_stdout(stdout) is None


def test_main_arm_failure_takes_precedence_over_partial_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed arm must exit EXIT_HARD_FAILURE (1) even when a repo was budget-cut (3)."""
    from coordination.merge_shepherd_pass import PassSummary

    import scripts.merge_shepherd_pass as msp

    summary = PassSummary()
    summary.armed = [{"repo": "D-sorganization/Runner_Dashboard", "pr": 42, "head_sha": "abc1234", "dry_run": False}]
    summary.errors = ["D-sorganization/UpstreamDrift: repo_scan_budget_exhausted"]

    monkeypatch.setattr(msp, "run_merge_shepherd_pass", lambda **kw: summary)
    _fresh_run_clock(monkeypatch)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_live_arming", lambda **kw: True)
    monkeypatch.setattr(
        msp,
        "_arm_via_guard",
        lambda repo, pr, **kw: {"exit_code": 1, "armed": False, "error": "GraphQL 403"},
    )

    code = msp.main(["--json"])
    assert code == msp.EXIT_HARD_FAILURE


def _inert_holds_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    *,
    fetch: Callable[[str, str], list[dict[str, Any]]],
    snapshot: Path | None = None,
    mode: str = "required",
) -> tuple[int, dict[str, Any], list[str]]:
    """Run ``main`` up to a hold-read failure: no repo is scanned, nothing is armed."""
    from functools import partial

    from coordination.merge_shepherd_pass import HoldReadRateLimiter

    _fresh_run_clock(monkeypatch)
    monkeypatch.setattr(msp, "_HOLDS_READ_LIMITER", HoldReadRateLimiter())
    real_policy = msp.resolve_hub_holds_policy
    monkeypatch.setattr(
        msp,
        "resolve_hub_holds_policy",
        partial(real_policy, max_attempts=3, backoff_sec=(), sleep=lambda _seconds: None),
    )
    monkeypatch.setenv("MERGE_SHEPHERD_HUB_HOLDS", mode)
    monkeypatch.setenv("RUNNER_DASHBOARD_URL", "https://hub.test")
    monkeypatch.setenv("HUB_FLEET_TOKEN", "fleet-token")
    if snapshot is None:
        monkeypatch.delenv("MERGE_SHEPHERD_HOLDS_SNAPSHOT", raising=False)
    else:
        monkeypatch.setenv("MERGE_SHEPHERD_HOLDS_SNAPSHOT", str(snapshot))
    monkeypatch.setattr(msp, "_fetch_hub_holds", fetch)
    monkeypatch.setattr(msp, "_post_isa18_event", lambda _payload: None)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "step_summary.md"))
    monkeypatch.delenv("MERGE_SHEPHERD_LIVE", raising=False)
    actions: list[str] = []
    monkeypatch.setattr(msp, "_arm_via_guard", lambda *a, **k: actions.append("arm"))
    monkeypatch.setattr(msp, "_disarm_via_guard", lambda *a, **k: actions.append("disarm"))
    monkeypatch.setattr(msp, "_graphql", lambda *_a, **_k: pytest.fail("no repo may be read after a hold failure"))
    code = msp.main(["--repo-root", str(tmp_path), "--json"])
    return code, json.loads(capsys.readouterr().out), actions


def _holds_reads(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in payload["guards"] if row["guard"] == "holds_read"]


def test_main_holds_receipt_keeps_every_attempt_and_exactly_one_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import threading

    from coordination.merge_shepherd_pass import HoldFetchTimeout

    def _timeout(_url: str, _token: str) -> list[dict[str, object]]:
        raise HoldFetchTimeout(0.5, threading.Event(), {})

    code, payload, actions = _inert_holds_main(monkeypatch, capsys, tmp_path, fetch=_timeout)

    assert code == msp.EXIT_HARD_FAILURE == 1
    reads = _holds_reads(payload)
    assert [row.get("attempt") for row in reads if row["status"] == "timeout"] == [1, 2, 3]
    terminals = [row for row in reads if row["status"] in {"ok", "snapshot", "holds_unavailable"}]
    assert [row["status"] for row in terminals] == ["holds_unavailable"]
    assert [row["guard"] for row in payload["guards"]].count("run_age_clock") == 1
    actions_rows = [row for row in payload["guards"] if row["guard"] == "actions"]
    assert len(actions_rows) == 1
    assert actions_rows[0]["status"] == "zero"
    assert actions == []
    assert payload["armed"] == [] and payload["executed"] == []


def test_main_holds_receipt_uses_a_fresh_snapshot_as_the_terminal_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from datetime import UTC, datetime

    from tests.unit.test_merge_shepherd_pass import _holds_row, _write_holds_snapshot

    snapshot = tmp_path / "holds-snapshot.json"
    _write_holds_snapshot(snapshot, fetched_at=datetime.now(UTC), holds=[_holds_row("cached")])

    def _unreachable(_url: str, _token: str) -> list[dict[str, object]]:
        raise OSError("network_down")

    code, payload, actions = _inert_holds_main(monkeypatch, capsys, tmp_path, fetch=_unreachable, snapshot=snapshot)

    assert code == msp.EXIT_PARTIAL_COVERAGE == 3
    reads = _holds_reads(payload)
    assert [row.get("attempt") for row in reads if row["status"] == "unreachable"] == [1, 2, 3]
    terminals = [row for row in reads if row["status"] in {"ok", "snapshot", "holds_unavailable"}]
    assert [row["status"] for row in terminals] == ["snapshot"]
    assert payload["status"] == "holds_stale"
    assert actions == []
    assert payload["armed"] == [] and payload["executed"] == []


def test_main_never_publishes_a_mapping_key_from_a_bad_envelope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The receipt cites trusted field presence, never the keys a body happened to carry (#5205)."""
    from coordination.merge_shepherd_pass import HoldsEnvelopeError

    def _bad_envelope(_url: str, _token: str) -> list[dict[str, Any]]:
        raise HoldsEnvelopeError("holds_envelope_path", {"path": 5, "secret": "hunter2"})  # pragma: allowlist secret

    code, payload, actions = _inert_holds_main(monkeypatch, capsys, tmp_path, fetch=_bad_envelope)

    assert code == msp.EXIT_HARD_FAILURE
    assert actions == []
    blob = json.dumps(payload)
    assert "secret" not in blob and "hunter2" not in blob
    received = [row["received"] for row in _holds_reads(payload) if row.get("received")]
    assert received == ["object(fields=2, holds=absent, path=not_str)"]


def test_main_never_publishes_a_url_from_a_transport_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """urllib puts the request URL in its message, so only a typed reason is published (#5205)."""
    import urllib.error
    import urllib.request

    secret_url = "https://svc-user:s3cr3t@hub.example/api?access_token=abc123"  # pragma: allowlist secret

    def _urlopen(*_args: object, **_kwargs: object) -> object:
        raise urllib.error.URLError(f"<urlopen error {secret_url}>")

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    code, payload, actions = _inert_holds_main(monkeypatch, capsys, tmp_path, fetch=msp._fetch_hub_holds)

    assert code == msp.EXIT_HARD_FAILURE
    assert actions == []
    blob = json.dumps(payload)
    for raw in ("svc-user", "s3cr3t", "access_token", "abc123", "hub.example"):
        assert raw not in blob


def test_main_never_publishes_an_unknown_mode_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A typo'd mode is refused as a fixed code; its spelling is not a citation (#5205)."""
    mode = "hunter2-secret-spelling"

    def _must_not_read(_url: str, _token: str) -> list[dict[str, Any]]:
        raise AssertionError("an unknown mode must be refused before the hub is read")

    code, payload, actions = _inert_holds_main(monkeypatch, capsys, tmp_path, fetch=_must_not_read, mode=mode)

    assert code == msp.EXIT_HARD_FAILURE
    assert actions == []
    assert payload["holds_unavailable"] == "holds_unavailable:unknown_mode"
    assert mode not in json.dumps(payload)


def test_exit_code_6_is_a_named_state_not_success_or_generic_failure() -> None:
    assert msp.EXIT_CLOCK_FUTURE == 6
    assert msp.RUN_AGE_EXIT_CODES["clock_future"] == 6
    assert msp.pass_state_for_exit_code(6) == "clock_future"
    assert msp.pass_state_for_exit_code(6) not in {"completed", msp.PASS_STATE_HARD_FAILURE}
    assert msp.pass_state_for_exit_code(0) == "completed"
    assert msp.pass_state_for_exit_code(1) == msp.PASS_STATE_HARD_FAILURE
    assert msp.pass_state_for_exit_code(99) == msp.PASS_STATE_HARD_FAILURE
    assert len(set(msp.RUN_AGE_EXIT_CODES.values())) == len(msp.RUN_AGE_EXIT_CODES)
    assert msp.EXIT_OK not in msp.RUN_AGE_EXIT_CODES.values()
