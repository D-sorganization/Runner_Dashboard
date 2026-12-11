"""Creation-time WIP admission gate and GitHub-computed opened_while_over_cap (#5068)."""

from __future__ import annotations

import json
import os
import subprocess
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
