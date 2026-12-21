"""Creation-time WIP admission gate and GitHub-computed opened_while_over_cap (#5068)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from coordination.wip_gate import (
    HOLD_LABEL,
    PrRecord,
    admission,
    opened_while_over_cap,
    opening_identity,
    plan_backstop_holds,
)
from coordination.wip_gate_report import record_from_node
from staff.gh_wip_gate_guard import check_wip_gate

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_reservations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_WIP_GATE_RESERVATION_DIR", str(tmp_path / "wip-reservations"))


T0 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
ORG = "D-sorganization"


def _pr(repo: str, number: int, minutes: int, **kw: object) -> PrRecord:
    created = T0 + timedelta(minutes=minutes)
    fields: dict[str, object] = {"author": "d-sorgclaudeagent[bot]", "activated_at": created, **kw}
    return PrRecord(repo=f"{ORG}/{repo}", number=number, created_at=created, **fields)  # type: ignore[arg-type]


def _fleet(n: int, repos: int = 5) -> list[PrRecord]:
    return [_pr(f"R{i % repos}", 100 + i, i) for i in range(n)]


@pytest.mark.parametrize(
    ("author", "labels", "expected"),
    [
        ("d-sorgclaudeagent[bot]", (), "claude"),
        ("d-sorgagyagent", (), "antigravity"),
        ("app/d-sorg-runner-dashboard", (), "runner-dashboard"),
        ("d-sorg-runner-dashboard[bot]", ("agent:codex",), "codex"),
        ("dieterolson", (), "owner"),
        ("somebody", (), "unknown"),
        ("app/d-sorg-runner-dashboard", ("agent:codex", "agent:claude"), "unknown"),
    ],
)
def test_opening_identity_resolves_label_then_login(author: str, labels: tuple[str, ...], expected: str) -> None:
    assert opening_identity(author, frozenset(labels)) == expected


LATER = T0 + timedelta(hours=1)
HELD = frozenset({"do-not-merge"})


@pytest.mark.parametrize(
    ("records", "repo", "identity", "expected"),
    [
        ([], "R0", "unknown", (False, "unknown_identity", 0, 0)),
        (
            [*_fleet(9), _pr("R0", 900, 1, activated_at=None), _pr("R4", 901, 1, labels=HELD)],
            "R4",
            "claude",
            (True, "ok", 9, 1),
        ),
        (_fleet(10), "Fresh", "claude", (False, "fleet_cap", 10, 0)),
        ([_pr("UD", n, n) for n in range(4)], "UD", "gemini", (False, "repo_cap", 4, 4)),
        ([_pr("UD", n, n, closed_at=T0 + timedelta(minutes=30)) for n in range(4)], "UD", "claude", (True, "ok", 0, 0)),
    ],
    ids=["unknown-identity-first", "drafts-held-free", "fleet-cap", "repo-cap", "closed-free"],
)
def test_admission(records: list[PrRecord], repo: str, identity: str, expected: tuple[object, ...]) -> None:
    v = admission(records, f"{ORG}/{repo}", identity, at=LATER)
    assert (v.allowed, v.reason, v.fleet_active, v.repo_active) == expected


def test_fan_out_counts_one_per_target_repo() -> None:
    """O2: one change sent to N repos counts N times against the cap."""
    records = [*_fleet(8), *(_pr(f"Fan{i}", 500 + i, 60, author="d-sorggeminiagent[bot]") for i in range(3))]
    assert opened_while_over_cap(records).by_identity == {"gemini": 1}


def test_draft_promoted_over_cap_is_counted_at_ready_time() -> None:
    """Tools#6307 path: opened draft_no_arm, readied by another bot while the fleet was full."""
    ready = T0 + timedelta(hours=2)
    promoted = _pr(
        "Tools", 6307, 0, author="app/d-sorg-runner-dashboard", activated_at=ready, promoted_by="d-sorgcodexagent[bot]"
    )
    report = opened_while_over_cap([*_fleet(10), promoted])
    assert report.total == 1
    ((pr, reason),) = report.rows
    assert (pr.number, pr.identity, pr.promoted_by, reason) == (
        6307,
        "runner-dashboard",
        "d-sorgcodexagent[bot]",
        "fleet_cap",
    )


def test_unknown_identity_is_counted_and_unpromoted_draft_is_not() -> None:
    records = [*_fleet(10), _pr("UD", 9, 60, author="somebody"), _pr("Tools", 7, 30, activated_at=None)]
    assert opened_while_over_cap(records).by_identity == {"unknown": 1}


def test_backstop_holds_open_agent_prs_admitted_over_cap_but_not_owner_or_held() -> None:
    over = [
        _pr("UD", 1, 90),
        _pr("UD", 2, 91, author="dieterolson"),
        _pr("UD", 3, 92, labels=frozenset({HOLD_LABEL})),
        _pr("UD", 4, 93, closed_at=T0 + timedelta(hours=3)),
    ]
    holds = plan_backstop_holds([*_fleet(10), *over])
    assert [(r.repo, r.number) for r in holds] == [(f"{ORG}/UD", 1)]


def _node(i: int, repo: str = "R", **kw: object) -> dict[str, object]:
    return {
        "number": i,
        "createdAt": "2026-12-09T10:00:00Z",
        "isDraft": False,
        "repository": {"nameWithOwner": f"{ORG}/{repo}{i % 5 if repo == 'R' else ''}"},
        "author": {"login": "d-sorgclaudeagent"},
        **kw,
    }


def _runner(n_open: int, calls: list[list[str]]):  # type: ignore[no-untyped-def]
    def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        lines = [f"{ORG}/R0"] if cmd[1:3] == ["repo", "view"] else [json.dumps(_node(i)) for i in range(n_open)]
        out = "\n".join(lines)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    return run


ENV = {"STAFF_ROLE": "issue-remediator"}


def test_guard_ignores_unrelated_and_draft_commands() -> None:
    calls: list[list[str]] = []
    run = _runner(20, calls)
    assert check_wip_gate(["pr", "list"], "gh", env=ENV, run=run) == (True, "")
    assert check_wip_gate(["pr", "create", "--draft", "-R", f"{ORG}/R0"], "gh", env=ENV, run=run) == (True, "")
    assert check_wip_gate(["pr", "ready", "5", "--undo"], "gh", env=ENV, run=run) == (True, "")
    assert calls == []


def test_guard_refuses_create_and_ready_over_cap_resolving_ready_repo_from_cwd() -> None:
    ok, err = check_wip_gate(["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=ENV, run=_runner(10, []))
    assert not ok and "wip-gate" in err and "fleet_cap" in err and "--draft" in err
    calls: list[list[str]] = []
    ok, err = check_wip_gate(["pr", "ready", "12"], "gh", env=ENV, run=_runner(10, calls))
    assert not ok and "fleet_cap" in err and calls[0][1:3] == ["repo", "view"]


def test_guard_allows_headroom_and_red_main_and_refuses_unknown_identity() -> None:
    argv = ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"]
    assert check_wip_gate(argv, "gh", env=ENV, run=_runner(3, []))[0]
    ok, err = check_wip_gate(argv, "gh", env={}, run=_runner(3, []))
    assert not ok and "unknown_identity" in err


def test_guard_fails_closed_when_github_is_unreadable_and_honours_bypass() -> None:
    def broken(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")

    argv = ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"]
    ok, err = check_wip_gate(argv, "gh", env=ENV, run=broken)
    assert not ok and "unavailable" in err
    assert check_wip_gate(argv, "gh", env={**ENV, "GH_BYPASS_WIP_GATE": "1"}, run=broken) == (True, "")


def test_guard_exempts_red_main_fix() -> None:
    argv = ["pr", "create", "-R", f"{ORG}/R0", "-t", "fix(ci): red main"]
    assert check_wip_gate(argv, "gh", env=ENV, run=_runner(10, []))[0]


def test_graphql_node_activates_at_last_ready_event_and_report_window_filters() -> None:
    ready = {"nodes": [{"createdAt": "2026-12-09T11:30:11Z", "actor": {"login": "d-sorgcodexagent"}}]}
    node = _node(6307, "Tools", author={"login": "d-sorg-runner-dashboard"}, timelineItems=ready)
    rec = record_from_node(node)
    assert (rec.activated_at, rec.promoted_by) == (datetime(2026, 12, 9, 11, 30, 11, tzinfo=UTC), "d-sorgcodexagent")
    assert record_from_node({**node, "isDraft": True}).activated_at is None
    assert record_from_node({**node, "timelineItems": {"nodes": []}}).activated_at == T0
    assert opened_while_over_cap([*_fleet(10), rec], since=T0 + timedelta(hours=3)).total == 0


@pytest.mark.parametrize(
    "prefix",
    [["-R", f"{ORG}/Other"], [f"-R{ORG}/Other"], ["--repo", f"{ORG}/Other"], [f"--repo={ORG}/Other"]],
)
@pytest.mark.parametrize("verb", ["create", "ready"])
def test_guard_honours_global_repo_flag_before_pr(prefix: list[str], verb: str) -> None:
    """`gh -R <repo> pr create|ready` (global flag) is gated against that repo (FIX-1)."""
    calls: list[list[str]] = []
    tail = ["-t", "feat: x"] if verb == "create" else ["12"]
    ok, err = check_wip_gate([*prefix, "pr", verb, *tail], "gh", env=ENV, run=_runner(10, calls))
    assert not ok and f"{ORG}/Other" in err and "fleet_cap" in err
    assert all(cmd[1:3] != ["repo", "view"] for cmd in calls)


def test_guard_allows_global_repo_flag_with_headroom() -> None:
    argv = ["-R", f"{ORG}/R0", "pr", "create", "-t", "feat: x"]
    assert check_wip_gate(argv, "gh", env=ENV, run=_runner(3, []))[0]


@pytest.mark.parametrize(
    ("draft_tok", "allowed_over_cap"),
    [("--draft=true", True), ("--draft=false", False), ("--draft", True)],
)
def test_guard_parses_draft_boolean_value(draft_tok: str, allowed_over_cap: bool) -> None:
    calls: list[list[str]] = []
    argv = ["pr", "create", draft_tok, "-R", f"{ORG}/R0", "-t", "feat: x"]
    ok, _ = check_wip_gate(argv, "gh", env=ENV, run=_runner(10, calls))
    assert ok is allowed_over_cap
    if allowed_over_cap:
        assert calls == []


def test_guard_concurrent_contenders_only_one_wins_last_slot() -> None:
    """TOCTOU (issuecomment-7574922472): two concurrent callers, one slot left, one admission."""
    argv = ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"]
    run = _runner(9, [])
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: check_wip_gate(argv, "gh", env=ENV, run=run), range(2)))
    assert sorted(ok for ok, _ in results) == [False, True]


class _FakeGitHubServer:
    """Shared authoritative GitHub ref store, as seen by two different hosts."""

    def __init__(self) -> None:
        self.refs: dict[str, str] = {}
        self.commits: dict[str, str] = {}
        self.parents: dict[str, str | None] = {}
        self.deletes: list[str] = []
        self.lock = threading.Lock()
        self.counter = 0
        # Optional hook invoked (under the lock) just before a slot ref is updated, to simulate another
        # host re-targeting the slot in the interval between our listing read and our compare-and-swap.
        self.on_patch: object = None
        # Optional hook invoked (under the lock) just before a ref create is applied, to
        # simulate another host creating the same generation ref in the interval.
        self.on_create: object = None

    def _descends_from(self, sha: str, ancestor: str) -> bool:
        """True when ``ancestor`` is reachable from ``sha`` through recorded commit parents."""
        seen: set[str] = set()
        current: str | None = sha
        while current is not None and current not in seen:
            if current == ancestor:
                return True
            seen.add(current)
            current = self.parents.get(current)
        return False

    def runner(self, n_open: int):  # type: ignore[no-untyped-def]
        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            def done(out: str, rc: int = 0, err: str = "") -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(cmd, rc, out, err)

            if cmd[1:3] == ["repo", "view"]:
                return done(f"{ORG}/R0\n")
            if "graphql" in cmd:
                return done("\n".join(json.dumps(_node(i)) for i in range(n_open)))
            if len(cmd) < 3 or cmd[1] != "api":
                return done("", 1, "unexpected command")
            path = cmd[2]
            fields: dict[str, str] = {}
            method = "GET"
            it = iter(range(len(cmd)))
            for i in it:
                if cmd[i] == "-X" and i + 1 < len(cmd):
                    method = cmd[i + 1]
                elif cmd[i] in ("-f", "-F") and i + 1 < len(cmd):
                    key, _, value = cmd[i + 1].partition("=")
                    fields[key] = value
            if path.endswith("/commits/HEAD"):
                return done("headsha\ttreesha\n")
            if "/git/matching-refs/" in path:
                with self.lock:
                    lines = [f"{ref}\t{sha}" for ref, sha in sorted(self.refs.items())]
                return done("\n".join(lines) + ("\n" if lines else ""))
            if "/git/ref/" in path and method == "GET":
                name = "refs/" + path.rsplit("/git/ref/", 1)[-1]
                with self.lock:
                    sha = self.refs.get(name)
                if sha is None:
                    return done("", 404, "HTTP 404 Not Found")
                return done(sha + "\n")
            if path.endswith("/git/commits") and method == "POST":
                with self.lock:
                    self.counter += 1
                    sha = f"commit{self.counter}"
                    self.commits[sha] = fields.get("message", "")
                    self.parents[sha] = fields.get("parents[]")
                return done(sha + "\n")
            if "/git/commits/" in path:
                return done(self.commits.get(path.rsplit("/", 1)[-1], "") + "\n")
            if path.endswith("/git/refs") and method == "POST":
                with self.lock:  # atomic server-side ref creation: one winner only
                    ref = fields.get("ref", "")
                    if self.on_create is not None:
                        self.on_create(ref)  # type: ignore[operator]
                    if ref in self.refs:
                        return done("", 422, "Reference already exists")
                    self.refs[ref] = fields.get("sha", "")
                return done(ref + "\n")
            if "/git/refs/" in path and method == "PATCH":
                name = "refs/" + path.rsplit("/git/refs/", 1)[-1]
                new = fields.get("sha", "")
                with self.lock:  # atomic compare-and-swap: the fast-forward check and write share the lock
                    if self.on_patch is not None:
                        self.on_patch(name)  # type: ignore[operator]
                    current = self.refs.get(name)
                    if current is None:
                        return done("", 404, "HTTP 404 Not Found")
                    if fields.get("force", "false") != "true" and not self._descends_from(new, current):
                        return done("", 422, "Update is not a fast forward")
                    self.refs[name] = new
                return done("")
            if "/git/refs/" in path and method == "DELETE":
                with self.lock:
                    self.deletes.append("refs/" + path.rsplit("/git/refs/", 1)[-1])
                    self.refs.pop("refs/" + path.rsplit("/git/refs/", 1)[-1], None)
                return done("")
            return done("", 1, f"unexpected api path {path}")

        return run


def test_guard_multihost_contenders_only_one_wins_last_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Multi-host (issuecomment-7576017014): separate hosts, one authoritative store, one slot."""
    monkeypatch.delenv("GH_WIP_GATE_RESERVATION_DIR", raising=False)
    server = _FakeGitHubServer()
    env = {**ENV, "GH_WIP_GATE_RESERVATION_REPO": f"{ORG}/Runner_Dashboard"}
    argv = ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(check_wip_gate, argv, "gh", env=env, run=server.runner(9)) for _ in range(2)]
        results = [f.result() for f in futures]
    assert sorted(ok for ok, _ in results) == [False, True]
    assert len(server.refs) == 1


def _wrap_ref_failures(
    server: _FakeGitHubServer,
    n_open: int,
    *,
    post_rc: int | None = None,
    post_err: str = "",
    patch_rc: int = 0,
    gen_rc: int = 0,
):  # type: ignore[no-untyped-def]
    base = server.runner(n_open)
    seen: list[list[str]] = []

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:  # type: ignore[override]
        seen.append(cmd)
        if len(cmd) >= 3 and cmd[1] == "api":
            path = cmd[2]
            if post_rc is not None and path.endswith("/git/refs") and "POST" in cmd:
                return subprocess.CompletedProcess(cmd, post_rc, "", post_err)
            if gen_rc and path.endswith("/git/refs") and "POST" in cmd and any("-g-" in tok for tok in cmd):
                return subprocess.CompletedProcess(cmd, gen_rc, "", "HTTP 403 Forbidden")
            if patch_rc and "/git/refs/" in path and "PATCH" in cmd:
                return subprocess.CompletedProcess(cmd, patch_rc, "", "HTTP 403 Forbidden")
        return base(cmd, **kw)  # type: ignore[arg-type]

    return run, seen


def _guard_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.delenv("GH_WIP_GATE_RESERVATION_DIR", raising=False)
    return {**ENV, "GH_WIP_GATE_RESERVATION_REPO": f"{ORG}/Runner_Dashboard"}


def _seed_slot(server: _FakeGitHubServer, slot: int, message: str) -> None:
    sha = f"seed{slot}"
    server.commits[sha] = message
    server.parents[sha] = None
    server.refs[f"refs/wip-gate-reservations/slot-{slot}"] = sha


def _live_slot(server: _FakeGitHubServer, slot: int) -> None:
    now = datetime.now(UTC)
    _seed_slot(
        server,
        slot,
        _reservation_payload(created=now, expires=now + timedelta(seconds=180), repo=f"{ORG}/Live{slot}"),
    )


def test_guard_fails_closed_immediately_when_ref_post_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _FakeGitHubServer()
    run, seen = _wrap_ref_failures(server, 0, post_rc=403, post_err="HTTP 403 Forbidden")
    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=run
    )
    assert not ok and "reservation_unavailable" in err
    assert sum(1 for c in seen if c[2].endswith("/git/refs") and "POST" in c) == 1


def test_guard_fails_closed_when_ref_post_races_exhaust_all_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _FakeGitHubServer()
    run, seen = _wrap_ref_failures(server, 0, post_rc=422, post_err="HTTP 422 Reference already exists")
    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=run
    )
    assert not ok and "reservation_unavailable" in err
    assert sum(1 for c in seen if c[2].endswith("/git/refs") and "POST" in c) == 10


def test_guard_skips_corrupt_slot_ref_and_claims_next_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _FakeGitHubServer()
    _seed_slot(server, 0, "not json at all")
    ok, _err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=server.runner(0)
    )
    assert ok
    assert "refs/wip-gate-reservations/slot-1" in server.refs


def test_guard_keeps_expired_slot_when_takeover_is_forbidden_and_claims_next_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _FakeGitHubServer()
    now = datetime.now(UTC)
    payload = {
        "repo": f"{ORG}/R0",
        "created_at": (now - timedelta(seconds=360)).isoformat(),
        "expires_at": (now - timedelta(seconds=60)).isoformat(),
    }
    _seed_slot(server, 0, f"wip\n{json.dumps(payload)}")
    run, _seen = _wrap_ref_failures(server, 0, gen_rc=403)
    ok, _err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=run
    )
    assert ok, _err
    assert "refs/wip-gate-reservations/slot-0" in server.refs
    assert "refs/wip-gate-reservations/slot-1" in server.refs


def _reservation_payload(*, created: datetime, expires: datetime, repo: str = f"{ORG}/R0") -> str:
    payload = {"repo": repo, "created_at": created.isoformat(), "expires_at": expires.isoformat()}
    return f"wip\n{json.dumps(payload)}"


def _expired_slot(server: _FakeGitHubServer, slot: int) -> None:
    now = datetime.now(UTC)
    _seed_slot(
        server, slot, _reservation_payload(created=now - timedelta(seconds=360), expires=now - timedelta(seconds=60))
    )


def test_guard_reclaims_expired_slot_by_generation_create(monkeypatch: pytest.MonkeyPatch) -> None:
    """The happy path reclaims an expired slot by generation create: no ref is updated or deleted."""
    server = _FakeGitHubServer()
    _expired_slot(server, 0)
    ok, _err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=server.runner(0)
    )
    assert ok
    assert server.refs["refs/wip-gate-reservations/slot-0"] == "seed0"
    assert "refs/wip-gate-reservations/slot-0-g-seed0" in server.refs
    assert "refs/wip-gate-reservations/slot-1" not in server.refs
    assert server.deletes == []


def test_guard_reclaims_slot_on_second_generation_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Second expiry (#5149 review): a superseded generation must not block reclaim.

    Slot 0 was reclaimed once (``slot-0-g-<sha1>`` -> sha2) and sha2 has also
    expired. With sha1 < sha2 the old canonical ``min(shas)`` re-selected sha1,
    whose generation ref already exists, deadlocking the slot forever.
    """
    server = _FakeGitHubServer()
    now = datetime.now(UTC)
    expired_msg = _reservation_payload(created=now - timedelta(seconds=360), expires=now - timedelta(seconds=60))
    sha1, sha2 = "a11111111111", "b22222222222"
    for sha in (sha1, sha2):
        server.commits[sha] = expired_msg
        server.parents[sha] = None
    server.refs["refs/wip-gate-reservations/slot-0"] = sha1
    server.refs[f"refs/wip-gate-reservations/slot-0-g-{sha1[:12]}"] = sha2
    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=server.runner(0)
    )
    assert ok, err
    assert f"refs/wip-gate-reservations/slot-0-g-{sha2[:12]}" in server.refs
    assert "refs/wip-gate-reservations/slot-1" not in server.refs


def test_guard_reclaims_slot_on_third_generation_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Third expiry (#5149 review): supersession is transitive, so only the chain tip is reclaimed.

    Slot 0 was reclaimed twice (``slot-0-g-<sha1>`` -> sha2, ``slot-0-g-<sha2>`` -> sha3)
    and sha3 has also expired. With sha1 < sha2 < sha3, the old canonical ``min(shas)``
    re-selected sha1, whose generation ref already exists, so the slot could never be
    reclaimed again.
    """
    server = _FakeGitHubServer()
    now = datetime.now(UTC)
    expired_msg = _reservation_payload(created=now - timedelta(seconds=360), expires=now - timedelta(seconds=60))
    sha1, sha2, sha3 = "a11111111111", "b22222222222", "c33333333333"
    for sha in (sha1, sha2, sha3):
        server.commits[sha] = expired_msg
        server.parents[sha] = None
    server.refs["refs/wip-gate-reservations/slot-0"] = sha1
    server.refs[f"refs/wip-gate-reservations/slot-0-g-{sha1[:12]}"] = sha2
    server.refs[f"refs/wip-gate-reservations/slot-0-g-{sha2[:12]}"] = sha3
    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=server.runner(0)
    )
    assert ok, err
    assert f"refs/wip-gate-reservations/slot-0-g-{sha3[:12]}" in server.refs
    assert "refs/wip-gate-reservations/slot-1" not in server.refs


def test_guard_expired_slot_takeover_never_removes_newer_owners_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interval acceptance (#5113): host B creates the generation ref between A's read and A's create.

    A's create must lose, leaving B's reservation in place; A then falls back to another
    slot instead of handing slot 0 out a second time.
    """
    server = _FakeGitHubServer()
    _expired_slot(server, 0)
    now = datetime.now(UTC)
    newer_sha = "newer-owner"
    server.commits[newer_sha] = _reservation_payload(created=now, expires=now + timedelta(seconds=180))
    server.parents[newer_sha] = None
    gen_ref = "refs/wip-gate-reservations/slot-0-g-seed0"

    def host_b_takes_over(ref: str) -> None:
        if ref == gen_ref and ref not in server.refs:
            server.refs[ref] = newer_sha

    server.on_create = host_b_takes_over
    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=server.runner(0)
    )
    assert ok, err
    assert server.refs[gen_ref] == newer_sha
    assert server.refs["refs/wip-gate-reservations/slot-0"] == "seed0"
    assert server.deletes == []
    assert "refs/wip-gate-reservations/slot-1" in server.refs


def test_guard_expired_slot_takeover_creates_generation_ref_and_never_patches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live-probe acceptance (#5113): takeover must create, never PATCH in place.

    A live probe on 2026-12-11 proved GitHub's REST ref update accepts
    non-fast-forward writes even with ``force=false``, so the former PATCH
    compare-and-swap could silently overwrite a newer owner's reservation. The
    takeover now creates one deterministic generation ref named from the expired
    sha; this test pins that contract (exactly one such create, no PATCH at all).
    """
    server = _FakeGitHubServer()
    _expired_slot(server, 0)
    base_run = server.runner(0)
    seen: list[list[str]] = []

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return base_run(cmd, **kw)  # type: ignore[arg-type]

    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=run
    )
    assert ok, err
    assert [cmd for cmd in seen if "PATCH" in cmd] == []
    creates = [cmd for cmd in seen if "POST" in cmd and cmd[2].endswith("/git/refs")]
    assert len(creates) == 1, creates
    assert "ref=refs/wip-gate-reservations/slot-0-g-seed0" in creates[0], creates[0]
    assert not any("force=true" in tok for cmd in seen for tok in cmd)


def test_guard_multihost_takeover_of_expired_slot_only_one_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two-host acceptance (#5113): 9 live + 1 expired, two hosts racing -- at most one takeover wins."""
    server = _FakeGitHubServer()
    for slot in range(9):
        _live_slot(server, slot)
    _expired_slot(server, 9)
    env = _guard_env(monkeypatch)
    argv = ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(check_wip_gate, argv, "gh", env=env, run=server.runner(0)) for _ in range(2)]
        results = [f.result() for f in futures]
    assert sorted(ok for ok, _ in results) == [False, True], results
    now = datetime.now(UTC)
    live = 0
    for sha in server.refs.values():
        payload = json.loads(server.commits[sha].splitlines()[-1])
        if datetime.fromisoformat(payload["expires_at"]) > now:
            live += 1
    assert live == 10
    assert "refs/wip-gate-reservations/slot-9-g-seed9" in server.refs
    assert server.deletes == []


def test_guard_fails_closed_when_all_slots_corrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _FakeGitHubServer()
    for slot in range(10):
        _seed_slot(server, slot, "not json at all")
    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=server.runner(0)
    )
    assert not ok and "reservation_unavailable" in err


@pytest.mark.parametrize("verb", ["create", "ready"])
def test_guard_honours_concatenated_repo_shorthand(verb: str) -> None:
    """``-R<owner/repo>`` (pflag shorthand) targets that repo, never the cwd fallback."""
    calls: list[list[str]] = []
    ok, err = check_wip_gate(["pr", verb, f"-R{ORG}/Other", "-t", "feat: x"], "gh", env=ENV, run=_runner(10, calls))
    assert not ok and f"{ORG}/Other" in err
    assert all(cmd[1:3] != ["repo", "view"] for cmd in calls)


@pytest.mark.parametrize(
    "argv",
    [
        ["-R", f"{ORG}/Other", "pr", "create", "-t", "feat: x"],
        ["--repo", f"{ORG}/Other", "pr", "ready", "7"],
        [f"-R{ORG}/Other", "pr", "create", "-t", "feat: x"],
        [f"--repo={ORG}/Other", "pr", "ready", "7"],
    ],
)
def test_guard_gates_global_repo_flag_before_pr(argv: list[str]) -> None:
    """A global ``-R/--repo`` before ``pr`` must not bypass the gate and sets the target repo."""
    calls: list[list[str]] = []
    ok, err = check_wip_gate(argv, "gh", env=ENV, run=_runner(10, calls))
    assert not ok and f"{ORG}/Other" in err and "fleet_cap" in err
    assert all(cmd[1:3] != ["repo", "view"] for cmd in calls)


def test_guard_ignores_global_repo_flag_with_non_activating_command() -> None:
    calls: list[list[str]] = []
    run = _runner(20, calls)
    assert check_wip_gate(["-R", f"{ORG}/R0", "pr", "list"], "gh", env=ENV, run=run) == (True, "")
    assert check_wip_gate(["-R", f"{ORG}/R0", "pr", "create", "--draft"], "gh", env=ENV, run=run) == (True, "")
    assert calls == []


def _load_wrapper():  # noqa: ANN202
    import importlib.util
    from importlib.machinery import SourceFileLoader
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "backend" / "staff" / "wrappers" / "gh"
    loader = SourceFileLoader("staff_wrappers_gh_5068", str(path))
    spec = importlib.util.spec_from_loader("staff_wrappers_gh_5068", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("args", "refused"),
    [
        (["pr", "create", "-t", "x"], True),
        (["-R", "o/r", "pr", "ready", "3"], True),
        (["pr", "create", "--draft"], False),
        (["pr", "ready", "3", "--undo"], False),
        (["pr", "list"], False),
    ],
)
def test_wrapper_fails_closed_when_wip_guard_raises(
    monkeypatch: pytest.MonkeyPatch, args: list[str], refused: bool
) -> None:
    import sys
    import types

    wrapper = _load_wrapper()
    ran: list[list[str]] = []

    def boom(*_a: object, **_k: object) -> tuple[bool, str]:
        raise RuntimeError("guard broke")

    monkeypatch.setitem(sys.modules, "staff.gh_wip_gate_guard", types.SimpleNamespace(check_wip_gate=boom))
    monkeypatch.setattr(wrapper, "_real_gh_path", lambda: "gh")
    monkeypatch.setattr(wrapper, "_inject_fleet_github_token", lambda env: env)
    monkeypatch.setattr(
        wrapper.subprocess, "run", lambda cmd, **_k: ran.append(cmd) or types.SimpleNamespace(returncode=0)
    )
    monkeypatch.setattr(sys, "argv", ["gh", *args])
    code = wrapper.main()
    assert (code == 2 and not ran) if refused else (code == 0 and ran)


_WIP_GATE_TOKENS = (
    "wip_gate",
    "wip-gate",
    "wip gate",
    "WIP_GATE",
    "check_wip_gate",
    "gh_wip_gate_guard",
)


def wip_gate_references(text: str) -> list[str]:
    """WIP-gate tokens present in ``text`` (case-insensitive); empty means no gate wiring."""
    lowered = text.lower()
    return [tok for tok in _WIP_GATE_TOKENS if tok.lower() in lowered]


_INSTALLED_SCAN_SKIP_SUFFIXES = frozenset({".pyc", ".pyo"})


def installed_wip_gate_references(root: Path) -> dict[str, list[str]]:
    """WIP-gate references in every live installed file under ``root``, keyed by relative path.

    Scans the whole installed tree, not just the credential helper, so a gate wired into any
    installed entry point is caught; byte-code caches and ``.bak`` backups are never executed.
    """
    found: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.suffix in _INSTALLED_SCAN_SKIP_SUFFIXES or ".bak" in path.name:
            continue
        try:
            refs = wip_gate_references(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if refs:
            found[path.relative_to(root).as_posix()] = refs
    return found


def test_guard_takeover_forbidden_with_no_free_slot_fails_closed_and_keeps_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-closed acceptance (#5113): 9 live + 1 expired, takeover create refused.

    With no free slot to fall back to, the guard must refuse and leave the expired
    ref exactly as it was -- never delete it, never re-target it.
    """
    server = _FakeGitHubServer()
    for slot in range(9):
        _live_slot(server, slot)
    _expired_slot(server, 9)
    run, _seen = _wrap_ref_failures(server, 0, gen_rc=403)
    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=run
    )
    assert not ok and "reservation_unavailable" in err
    assert server.refs["refs/wip-gate-reservations/slot-9"] == "seed9"
    assert server.deletes == []


def test_repo_shipped_installed_fleet_gh_source_has_no_wip_gate_references() -> None:
    """Installed-path acceptance (#5113), CI-checkable without an install host.

    The installed fleet-gh tree is shipped from ``deploy/fleet-gh`` in this repo;
    that source must carry zero WIP-gate references so enforcement stays advisory
    until a cutover explicitly wires the gate in.
    """
    root = Path(__file__).resolve().parents[2] / "deploy" / "fleet-gh"
    assert root.is_dir(), root
    for name in ("gh_app_credential.py", "gh"):
        path = root / name
        assert path.is_file(), path
    # Whole-tree scan (not just the two entry files above): a gate wired into any other
    # shipped installed entry point (e.g. ``gh-personal`` or ``git-credential-fleet-gh``)
    # must fail here in CI, not only on a host that sets FLEET_GH_INSTALL_DIR (#5113).
    refs = installed_wip_gate_references(root)
    assert refs == {}, f"deploy/fleet-gh references the WIP gate: {refs}"


def test_installed_wip_gate_references_scans_every_live_installed_file(tmp_path: Path) -> None:
    """Installed-path acceptance (#5113): the scan covers the whole installed tree, not one file.

    A gate wired into the installed ``bin/gh`` shim (or any other installed entry point) must be
    reported, while byte-code caches and timestamped ``.bak`` backups -- never executed -- are not.
    """
    (tmp_path / "gh_app_credential.py").write_text("def main() -> None: ...\n", encoding="utf-8")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "gh").write_text('#!/bin/sh\nexec python3 helper check_wip_gate "$@"\n', encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "gh_app_credential.cpython-312.pyc").write_text("wip_gate", encoding="utf-8")
    (tmp_path / "gh_app_credential.py.bak-2026-10-24").write_text("check_wip_gate", encoding="utf-8")
    assert installed_wip_gate_references(tmp_path) == {"bin/gh": ["wip_gate", "WIP_GATE", "check_wip_gate"]}
    (tmp_path / "bin" / "gh").write_text('#!/bin/sh\nexec gh "$@"\n', encoding="utf-8")
    assert installed_wip_gate_references(tmp_path) == {}


def test_installed_fleet_gh_wrapper_stays_advisory_for_wip_gate() -> None:
    """Installed-path acceptance (#5113): the deployed wrapper tree must not enforce the WIP gate.

    Runs only on a host that points ``FLEET_GH_INSTALL_DIR`` at an installed fleet-gh tree; the
    receipt (path + no WIP-gate references) is what a pre-enforcement cutover review records.
    """
    root = os.environ.get("FLEET_GH_INSTALL_DIR", "").strip()
    if not root:
        pytest.skip("FLEET_GH_INSTALL_DIR not set; installed-path verification runs on an install host")
    tree = Path(root)
    helper = tree / "gh_app_credential.py"
    assert helper.is_file(), helper
    refs = installed_wip_gate_references(tree)
    assert refs == {}, f"installed fleet-gh tree {tree} references the WIP gate {refs}; enforcement is not advisory"


# ---------------------------------------------------------------------------
# #5113 pre-enforcement acceptance evidence: reclaim/cleanup atomicity and
# installed-wrapper vs source parity. Test-only; adds no enforcement behaviour.
# ---------------------------------------------------------------------------


def require(condition: object, evidence: str) -> None:
    """Explicit-raise invariant check: bare ``assert`` statements are stripped by ``python -O``
    (and these evidence tests must hold when run with ``-O``), so mutation evidence raises here."""
    if not condition:
        raise AssertionError(evidence)


def _api_audit(calls: list[list[str]], scenario: str) -> None:
    """Fail if any recorded ``gh api`` call re-opens the #5113 check-then-delete window:
    an exact-ref probe (``GET …/git/ref/<name>``), an in-place ref write (DELETE/PATCH)
    or a force write. Ref *creation* (POST …/git/refs) is the eliminated-window mechanism."""
    for cmd in calls:
        joined = " ".join(cmd)
        if len(cmd) < 3 or cmd[1] != "api":
            continue
        require("DELETE" not in cmd and "PATCH" not in cmd, f"{scenario}: reclaim wrote a ref in place ({joined})")
        require("/git/ref/" not in cmd[2], f"{scenario}: reclaim probed one ref before writing it ({joined})")
        require(
            not any(tok in ("force=true", "force=True") for tok in cmd), f"{scenario}: reclaim force-wrote ({joined})"
        )


@pytest.mark.parametrize("scenario", ["free-slot", "expired-takeover", "full-with-expired", "corrupt", "race-lost"])
def test_guard_reclaim_never_checks_then_deletes_on_any_path(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    """Acceptance #5113 item 2: the TOCTOU window is *eliminated*, not merely untimed.

    Landed commit bf4c4926 deleted expired slot refs as two requests (exact-ref SHA probe,
    then DELETE by name), so a newer owner's reservation could be removed between them. Every
    reclaim path now ends in atomic ref creation; this pin replays each scenario against the
    recording fake server and refuses the pre-delete probe / DELETE / PATCH / force pattern.
    Fails first against bf4c4926 (probe + DELETE observed); passes on the generation mechanism.
    """
    server = _FakeGitHubServer()
    if scenario == "expired-takeover":
        _expired_slot(server, 0)
    elif scenario == "full-with-expired":
        for slot in range(9):
            _live_slot(server, slot)
        _expired_slot(server, 9)
    elif scenario == "corrupt":
        _seed_slot(server, 0, "not json at all")
    base_run = server.runner(0)
    calls: list[list[str]] = []

    def race_the_takeover(ref: str) -> None:
        if ref.endswith("-g-seed0"):
            server.refs[ref] = "other-host"

    if scenario == "race-lost":
        _expired_slot(server, 0)
        server.on_create = race_the_takeover

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return base_run(cmd, **kw)  # type: ignore[arg-type]

    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=run
    )
    require(ok, f"scenario {scenario!r} must stay admittable: {err}")
    _api_audit(calls, scenario)
    require(server.deletes == [], f"scenario {scenario!r} deleted refs: {server.deletes}")


def test_guard_source_contains_no_check_then_delete_cleanup_helper() -> None:
    """Acceptance #5113 item 2 (static pin): the check-then-delete cleanup is gone from the guard source.

    The behaviour matrix can only cover exercised paths; this text pin makes the elimination
    total for the shipped module: no ``_cleanup_expired_slot``, no ``-X DELETE``, no PATCH verb
    and no singular exact-ref probe path is constructible from the current guard.
    """
    source = (Path(__file__).resolve().parents[2] / "backend" / "staff" / "gh_wip_gate_guard.py").read_text(
        encoding="utf-8"
    )
    require("_cleanup_expired_slot" not in source, "guard still ships the check-then-delete cleanup helper")
    require("DELETE" not in source, "guard still issues a ref DELETE request")
    require("PATCH" not in source, "guard still updates slot refs in place")
    require("/git/ref/" not in source, "guard still probes one exact ref before acting on it")


def test_guard_takeover_commit_failure_leaves_previous_state_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    """Atomicity #5113 (failure path): a reclaim that dies at the commit write applies nothing.

    The takeover posts the reservation commit before creating its generation ref. When that
    commit write fails the guard must fail closed with the expired ref exactly as seeded:
    no generation ref, no ref create attempted, no delete or in-place update issued.
    """
    server = _FakeGitHubServer()
    _expired_slot(server, 0)
    base_run = server.runner(0)
    calls: list[list[str]] = []

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if len(cmd) > 3 and cmd[1] == "api" and cmd[2].endswith("/git/commits") and "POST" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 500 Server Error")
        return base_run(cmd, **kw)  # type: ignore[arg-type]

    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=run
    )
    require(not ok and "unavailable" in err, f"takeover commit failure must fail closed, got {(ok, err)!r}")
    require(
        server.refs == {"refs/wip-gate-reservations/slot-0": "seed0"},
        f"failed takeover left refs half-applied: {server.refs}",
    )
    require(server.deletes == [], f"failed takeover deleted refs: {server.deletes}")
    _api_audit(calls, "commit-failure takeover")
    require(
        not any(len(c) > 3 and c[1] == "api" and c[2].endswith("/git/refs") for c in calls),
        "ref create was attempted after its parent commit write failed",
    )


def test_guard_takeover_relist_failure_leaves_previous_state_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    """Atomicity #5113 (failure path): a reclaim that dies between attempts re-reads, never rewrites.

    The generation-ref create is refused (403), the loop re-lists, and that second listing
    itself fails. The guard must fail closed having mutated nothing: the expired ref and every
    live ref stand untouched, the refused generation was never written, nothing was deleted.
    """
    server = _FakeGitHubServer()
    _expired_slot(server, 0)
    base_run = server.runner(0)
    calls: list[list[str]] = []
    listings = 0

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        nonlocal listings
        calls.append(list(cmd))
        if len(cmd) > 3 and cmd[1] == "api" and cmd[2].endswith("/git/refs") and any("-g-" in tok for tok in cmd):
            return subprocess.CompletedProcess(cmd, 403, "", "HTTP 403 Forbidden")
        if "matching-refs" in " ".join(cmd):
            listings += 1
            if listings >= 2:
                return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502 Bad Gateway")
        return base_run(cmd, **kw)  # type: ignore[arg-type]

    ok, err = check_wip_gate(
        ["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=_guard_env(monkeypatch), run=run
    )
    require(not ok and "unavailable" in err, f"relisting failure must fail closed, got {(ok, err)!r}")
    require(
        server.refs == {"refs/wip-gate-reservations/slot-0": "seed0"},
        f"failed reclaim left refs half-applied: {server.refs}",
    )
    require(server.deletes == [], f"failed reclaim deleted refs: {server.deletes}")
    _api_audit(calls, "relist-failure reclaim")


def test_local_reservation_prune_failure_leaves_previous_state_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    """Atomicity #5113 (local directory mode): cleanup that dies mid-prune touches no reservation.

    ``_live_reservations`` prunes expired files before counting. If the unlink fails (e.g. a
    Windows lock), nothing may be half-applied: every file stays as seeded, no new reservation
    is written and admission fails closed rather than proceeding on a half-cleaned view.
    """
    directory = Path(os.environ["GH_WIP_GATE_RESERVATION_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    expired = directory / "expired.json"
    live = directory / "live.json"
    expired_payload = {"repo": f"{ORG}/R9", "created_at": (now - timedelta(seconds=400)).isoformat()}
    live_payload = {"repo": f"{ORG}/R8", "created_at": (now - timedelta(seconds=60)).isoformat()}
    expired.write_text(json.dumps(expired_payload), encoding="utf-8")
    live.write_text(json.dumps(live_payload), encoding="utf-8")
    live_before = live.read_bytes()
    real_unlink = Path.unlink

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "expired.json":
            raise OSError("simulated prune failure mid-cleanup")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    ok, err = check_wip_gate(["pr", "create", "-R", f"{ORG}/R0", "-t", "feat: x"], "gh", env=ENV, run=_runner(5, []))
    require(not ok and "unavailable" in err, f"prune failure must fail closed, got {(ok, err)!r}")
    require(expired.is_file(), "the failed cleanup half-removed the expired reservation")
    require(live.read_bytes() == live_before, "the failed cleanup mutated the live reservation")
    written = {p.name for p in directory.glob("*.json")}
    require(written == {"expired.json", "live.json"}, f"the failed cleanup still wrote a reservation: {written}")


def _fake_real_gh(root: Path) -> Path:
    """Inert stand-in for the real ``gh``: echoes each forwarded token, never touches GitHub."""
    script = root / "real-gh"
    script.write_text('#!/bin/sh\nfor a in "$@"; do printf "ARG=%s\\n" "$a"; done\nexit 0\n', encoding="utf-8")
    script.chmod(0o755)
    return script


def _fresh_fleet_gh_copy(dest: Path) -> Path:
    """Inert install of the shipped tree: what ``deploy/install-fleet-gh.sh`` copies, to a temp dir."""
    shutil.copytree(
        _FLEET_GH_SOURCE_DIR, dest, ignore=shutil.ignore_patterns("__pycache__"), copy_function=shutil.copy2
    )
    return dest


def _installed_fleet_gh_tree(dest: Path) -> Path:
    """Resolve the installed tree under test: the live install when ``FLEET_GH_INSTALL_DIR`` points
    at one, else an inert fresh copy of the shipped ``deploy/fleet-gh`` (install-fleet-gh.sh copies
    these files verbatim), so the parity receipt runs in CI without an install host and never skips."""
    raw = os.environ.get("FLEET_GH_INSTALL_DIR", "").strip()
    if raw:
        tree = Path(raw).expanduser()
        require((tree / "gh_app_credential.py").is_file(), f"FLEET_GH_INSTALL_DIR={raw} is not a fleet-gh tree")
        return tree
    return _fresh_fleet_gh_copy(dest / "installed-fleet-gh")


def _run_wrapper(root: Path, fake: Path, argv: list[str]) -> tuple[int, str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "STAFF_REAL_GH": str(fake),
        "FLEET_GH_APP_TOKEN": "ghs_paritytoken",
        "GH_BYPASS_DRAIN_GATE": "1",
    }
    for key in ("SYSTEMROOT", "COMSPEC", "PATHEXT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    done = subprocess.run(
        [sys.executable, str(root / "gh"), *argv],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return done.returncode, done.stdout, done.stderr


_INSTALLED_RECEIPT_FILES = ("gh", "gh-personal", "gh_app_credential.py", "git-credential-fleet-gh")


def fleet_gh_parity(source_root: Path, installed_root: Path, fake: Path) -> tuple[dict[str, str], list[list[str]]]:
    """Return ``(content_drift, behaviour_diffs)`` between shipped source and an installed tree.

    Content: SHA256 per shipped wrapper file (the #5131 receipt made CI-checkable). Behaviour:
    the same forwarded-command matrix through both ``gh`` shims with an inert stand-in real gh.
    Empty outputs mean the installed wrapper is the source version; a receipt is only valid
    when both views agree, since the #5113 risk is exactly the two diverging.
    """
    drift: dict[str, str] = {}
    for name in _INSTALLED_RECEIPT_FILES:
        source = source_root / name
        installed = installed_root / name
        if not source.is_file() or not installed.is_file():
            drift[name] = "present in only one tree"
            continue
        src_sha = hashlib.sha256(source.read_bytes()).hexdigest()
        inst_sha = hashlib.sha256(installed.read_bytes()).hexdigest()
        if src_sha != inst_sha:
            drift[name] = f"sha256 {inst_sha[:12]} != source {src_sha[:12]}"
    diffs: list[list[str]] = []
    for argv in _WRAPPER_MATRIX:
        src = _run_wrapper(source_root, fake, argv)
        inst = _run_wrapper(installed_root, fake, argv)
        if src != inst:
            diffs.append(argv)
    return drift, diffs


_FLEET_GH_SOURCE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "fleet-gh"
_WRAPPER_MATRIX = (
    ["pr", "create", "-t", "feat:x", "-R", f"{ORG}/R0"],
    ["pr", "ready", "3"],
    ["pr", "list"],
    ["--version"],
)


def test_installed_fleet_gh_wrapper_matches_source_behaviour(tmp_path: Path) -> None:
    """Acceptance #5113 item 3: installed wrapper ≡ shipped source, by content hash and behaviour.

    The #5131 receipt compared installed vs shipped ``gh_app_credential.py`` manually on one
    host; this makes the same receipt CI-checkable: every shipped wrapper file must hash
    identically in the installed tree, and every activation command must produce byte-identical
    wrapper behaviour (exit code, forwarded argv, stderr) through the real installed shim.
    On hosts with ``FLEET_GH_INSTALL_DIR`` set the live tree is compared; in CI the shipped
    tree is installed into a fresh copy first so the harness itself never skips and is proven
    live by the drift test below. Neither tree may reference the WIP gate, and every command
    must reach the real gh (advisory, fail-open on WIP) -- enforcement stays off until cutover.
    """
    installed = _installed_fleet_gh_tree(tmp_path)
    fake = _fake_real_gh(tmp_path)
    drift, diffs = fleet_gh_parity(_FLEET_GH_SOURCE_DIR, installed, fake)
    require(drift == {}, f"installed fleet-gh content drifted from the shipped source: {drift}")
    require(diffs == [], f"installed fleet-gh behaves differently from the source: {diffs}")
    for tree, label in ((_FLEET_GH_SOURCE_DIR, "shipped source"), (installed, "installed tree")):
        refs = installed_wip_gate_references(tree)
        require(refs == {}, f"{label} {tree} references the WIP gate {refs}; enforcement is not advisory")
        for argv in _WRAPPER_MATRIX:
            code, out, err = _run_wrapper(tree, fake, argv)
            require(
                code == 0 and all(f"ARG={token}" in out for token in argv) and err == "",
                f"{label} did not forward {argv} inertly to the real gh: {(code, out, err)!r}",
            )


def test_installed_fleet_gh_parity_receipt_detects_drift(tmp_path: Path) -> None:
    """The parity receipt must not be vacuous: an installed copy that drifted must be caught.

    Installs the shipped tree into an inert copy, then wires WIP-gate enforcement into the
    *installed* ``gh`` only (the exact divergence #5113 exists to catch: green source tests,
    different installed behaviour). Both the content hash and the behaviour matrix must flag
    the drifted shim while the untouched files stay clean. Always operates on a fresh copy,
    never on a live ``FLEET_GH_INSTALL_DIR`` tree.
    """
    installed = _fresh_fleet_gh_copy(tmp_path / "installed-drift")
    shim = installed / "gh"
    before = shim.read_text(encoding="utf-8")
    drifted = before.replace(
        "    args = list(sys.argv[1:])",
        "    args = list(sys.argv[1:])\n"
        '    if args[:2] == ["pr", "create"]:\n'
        '        sys.stderr.write("ERROR [wip-gate]: enforcing on installed copy\\n")\n'
        "        return 2",
        1,
    )
    require(drifted != before, "the drift seam no longer exists in deploy/fleet-gh/gh")
    shim.write_text(drifted, encoding="utf-8")
    fake = _fake_real_gh(tmp_path)
    drift, diffs = fleet_gh_parity(_FLEET_GH_SOURCE_DIR, installed, fake)
    require(set(drift) == {"gh"}, f"content receipt missed the drifted gh shim: {drift}")
    require(diffs == [_WRAPPER_MATRIX[0]], f"behaviour receipt missed the enforcement drift: {diffs}")
    require(
        installed_wip_gate_references(installed) != {},
        "the token scan missed the WIP gate wired into the installed shim",
    )
    installed_sha = hashlib.sha256((installed / "gh_app_credential.py").read_bytes()).hexdigest()
    source_sha = hashlib.sha256((_FLEET_GH_SOURCE_DIR / "gh_app_credential.py").read_bytes()).hexdigest()
    require(installed_sha == source_sha, "the simulated drift leaked beyond the shim")
