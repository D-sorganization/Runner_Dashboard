"""A fake Repository_Management checkout for the coordination API tests (#1229).

``FakeRM(tmp_path)`` writes tiny ``scripts/<name>.py`` modules that log their
argv to ``calls.log`` and print canned JSON from ``responses.json``. Tests set
responses with ``rm.respond(key, stdout=..., rc=..., stderr=...)`` where key is
``"<script>:<subcommand>"`` (``agent_communicate:list``) or ``"<script>"``.

The builders below (``claim_status``, ``lease_result``, ``board``) emit the
exact JSON shapes the real RM scripts print, so a test cannot pass against a
shape RM never produces. ``shared_scripts/agent_identity.py`` carries the
roster (``AGENT_IDS``) the API reads once via ``python -c``.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import identity
import pytest

SCRIPTS = ("agent_communicate", "check_agent_claim", "post_agent_lease", "release_agent_lease")
ROSTER = ("user", "orchestrator", "claude", "codex", "jules", "night-watch", "gemini")

_FAKE = """
import json, pathlib, sys, time, uuid
root = pathlib.Path(__file__).resolve().parents[1]
name = pathlib.Path(__file__).stem
argv = sys.argv[1:]
calls_dir = root / "calls"
calls_dir.mkdir(exist_ok=True)
(calls_dir / f"{time.time_ns()}_{uuid.uuid4().hex[:8]}.json").write_text(json.dumps([name, argv]), encoding="utf-8")
spec = json.loads((root / "responses.json").read_text(encoding="utf-8"))
cmd = next((a for a in argv if a in ("register", "list", "inbox", "send", "ack", "release")), "")
if cmd == "list" and "--all-repos" in argv and spec.get("no_all_repos"):
    sys.stderr.write("error: unrecognized arguments: --all-repos\\n")
    sys.exit(2)
r = spec.get(name + ":" + cmd) or spec.get(name) or {}
sys.stderr.write(r.get("stderr", ""))
out = r.get("stdout")
if out is not None:
    sys.stdout.write(out if isinstance(out, str) else json.dumps(out))
    sys.stdout.write("\\n")
sys.exit(r.get("rc", 0))
"""


class FakeRM:
    def __init__(self, root: Path) -> None:
        if not isinstance(root, Path):
            raise TypeError(f"FakeRM root must be a Path, got {type(root).__name__}")
        self.root = root
        scripts = root / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        # A regular package, not a namespace portion: with cwd at this checkout
        # ``python -m scripts.<name>`` must win over a regular ``scripts``
        # package elsewhere on PYTHONPATH (#5504). A namespace directory loses
        # to any regular package regardless of sys.path order.
        (scripts / "__init__.py").write_text("", encoding="utf-8")
        for name in SCRIPTS:
            (scripts / f"{name}.py").write_text(_FAKE, encoding="utf-8")
        self.set_roster(ROSTER)
        self._spec: dict[str, Any] = {}
        self._save()

    def _save(self) -> None:
        (self.root / "responses.json").write_text(json.dumps(self._spec), encoding="utf-8")

    def respond(self, key: str, stdout: Any = None, rc: int = 0, stderr: str = "") -> None:
        self._spec[key] = {"stdout": stdout, "rc": rc, "stderr": stderr}
        self._save()

    def set_roster(self, agents: tuple[str, ...] | None) -> None:
        """Write RM ``shared_scripts/agent_identity.py``; ``None`` removes it (roster unavailable).

        Pre: ``agents`` is ``None`` or a tuple of non-empty strings. The
        package carries an initializer for the same reason as ``scripts``
        (#5504): the bundled roster must resolve locally under ``python -c``
        with cwd here, not to a competing regular package on PYTHONPATH.
        """
        if agents is not None:
            if isinstance(agents, bool) or not isinstance(agents, tuple):
                raise TypeError(f"roster must be a tuple of strings or None, got {type(agents).__name__}")
            for agent in agents:
                if isinstance(agent, bool) or not isinstance(agent, str):
                    raise TypeError(f"roster entries must be strings, got {type(agent).__name__}")
                if not agent:
                    raise ValueError("roster entries must be non-empty strings")
        pkg = self.root / "shared_scripts"
        pkg.mkdir(exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        module = pkg / "agent_identity.py"
        if agents is None:
            module.unlink(missing_ok=True)
            return
        module.write_text(f"AGENT_IDS = {tuple(agents)!r}\n", encoding="utf-8")

    def disable_all_repos(self) -> None:
        self._spec["no_all_repos"] = True
        self._save()

    def calls(self) -> list[tuple[str, list[str]]]:
        calls_dir = self.root / "calls"
        if not calls_dir.exists():
            return []
        files = sorted(calls_dir.glob("*.json"))
        return [tuple(json.loads(p.read_text(encoding="utf-8"))) for p in files]


def patch_gh_list_fetch(monkeypatch: pytest.MonkeyPatch, fetch: Any) -> None:
    """Route paginated GitHub list reads and legacy ``evidence_fetch`` through the same fake."""
    from coordination import claims as claims_mod  # noqa: PLC0415
    from coordination import gh_cli  # noqa: PLC0415

    monkeypatch.setattr(claims_mod, "evidence_fetch", fetch)

    def list_pages(path: str) -> list[Any]:
        out = fetch(path)
        return out if isinstance(out, list) else []

    monkeypatch.setattr(gh_cli, "gh_api_json_all", list_pages)

    def single_json(path: str) -> Any:
        return fetch(path)

    monkeypatch.setattr(gh_cli, "gh_api_json", single_json)


def install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, principals: dict[str, identity.Principal], repos: str
) -> Iterator[FakeRM]:
    """Point the dashboard at a fresh ``FakeRM`` with ``principals`` keyed by bearer token; resets state around."""
    from coordination import board as board_mod  # noqa: PLC0415
    from coordination import claims as claims_mod  # noqa: PLC0415
    from coordination import gh_cli  # noqa: PLC0415
    from coordination import roster as roster_mod  # noqa: PLC0415

    from staff import fleet as staff_fleet  # noqa: PLC0415
    from staff import runner as runner_mod  # noqa: PLC0415
    from staff import scheduler as scheduler_mod  # noqa: PLC0415
    from staff import store as store_mod  # noqa: PLC0415

    fake = FakeRM(tmp_path / "rm")

    def _no_gh(_path: str) -> list[Any]:
        return []  # No live gh in a unit test (#3274).

    monkeypatch.setattr(claims_mod, "evidence_fetch", _no_gh)
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _no_gh)
    monkeypatch.setattr(gh_cli, "gh_api_json", _no_gh)
    monkeypatch.setenv("STAFF_RM_ROOT", str(fake.root))
    monkeypatch.setenv("STAFF_RM_PYTHON", sys.executable)
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "runs.sqlite3"))
    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    monkeypatch.setenv("STAFF_ROLES_DIR", str(tmp_path / "no-roles"))
    monkeypatch.setenv("STAFF_HOLDS_FILE", str(tmp_path / "holds.json"))
    monkeypatch.setenv("COORDINATION_REPOS", repos)
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "0")
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.setattr(staff_fleet, "peer_nodes", lambda: {})
    monkeypatch.setattr(identity.identity_manager, "verify_token", lambda raw: principals.get(raw))
    from coordination import claims_check_cache as claims_cache_mod  # noqa: PLC0415

    resets = (
        store_mod.reset_store, runner_mod.reset_runner, scheduler_mod.reset_scheduler,
        board_mod.reset_cache, roster_mod.reset_cache, claims_mod.reset_locks,
        claims_cache_mod.reset,
    )  # fmt: skip
    from coordination import jobs as jobs_mod  # noqa: PLC0415

    for reset in resets:
        reset()
    jobs_mod.reset_job_board_claim_state()
    yield fake
    board_mod.join_refreshes()  # no background refresh may outlive the test and touch the next one
    jobs_mod.reset_job_board_claim_state()
    for reset in reversed(resets):
        reset()


def bot(agent_id: str) -> identity.Principal:
    """A bot principal named by the ``agent-<name>`` convention."""
    return identity.Principal(id=agent_id, type="bot", name=agent_id, roles=["bot"])


def session(name: str, repo: str, issue: int = 7, agent: str = "claude") -> dict[str, Any]:
    """One presence record shaped like RM ``replay`` output."""
    return {
        "kind": "presence",
        "id": f"evt-{name}",
        "session": name,
        "repo": repo,
        "agent": agent,
        "issue": issue,
        "branch": f"feat/{name}",
        "paths": ["backend/x.py"],
        "goals": {"api": "ship"},
        "at": "2026-09-22T10:00:00+00:00",
        "expires": "2026-09-22T12:00:00+00:00",
    }


def board(*sessions: dict[str, Any], complete: bool = True, warnings: list[str] | None = None) -> dict[str, Any]:
    return {
        "ok": complete and not warnings,
        "complete": complete,
        "sessions": list(sessions),
        "messages": [],
        "conflicts": [],
        "warnings": warnings or [],
    }


def claim_status(held: bool, agent: str | None = None, reason: str = "", expires_at: str | None = None) -> dict:
    """``check_agent_claim`` stdout: ``ClaimStatus`` fields; ``reason`` is ``error:<Exc>`` when it failed open."""
    return {"held": held, "agent": agent, "reason": reason, "expires_at": expires_at}


def lease_result(
    *, label: bool = True, comment: bool = True, errors: list[str] | None = None, agent: str = "codex"
) -> dict[str, Any]:
    """``post_agent_lease`` stdout: ``LeaseWriteResult`` + ``ok``/``agent``/``expires_at`` (errors is a list)."""
    errs = list(errors or [])
    return {
        "label_updated": label,
        "comment_posted": comment,
        "receipt": "https://github.com/D-sorganization/Tools/issues/12#issuecomment-1" if comment else "",
        "errors": errs,
        "ok": label and comment and not errs,
        "agent": agent,
        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
    }


def release_result(*, label: bool = True, comment: bool = True, errors: list[str] | None = None) -> dict[str, Any]:
    """``release_agent_lease`` stdout (rc 1 when not ok): ``LeaseWriteResult`` + ``ok``."""
    out = lease_result(label=label, comment=comment, errors=errors)
    return {k: out[k] for k in ("label_updated", "comment_posted", "receipt", "errors", "ok")}


def issue(
    number: int,
    *,
    repo: str = "Tools",
    labels: list[str] | None = None,
    title: str = "do the thing",
    created_at: str = "2026-10-01T00:00:00Z",
) -> dict[str, Any]:
    """A GitHub ``GET /repos/.../issues`` entry, for ``coordination.claims.evidence_fetch`` fakes (#2782)."""
    return {
        "number": number,
        "title": title,
        "html_url": f"https://github.com/D-sorganization/{repo}/issues/{number}",
        "labels": [{"name": name} for name in (labels or [])],
        "updated_at": created_at,
        "created_at": created_at,
    }


def pr(
    number: int, *, closes: int, repo: str = "Tools", state: str = "open", merged_at: str | None = None
) -> dict[str, Any]:
    """A GitHub ``GET /repos/.../pulls`` entry whose body closes ``closes`` (#2782)."""
    return {
        "number": number,
        "title": "fix: thing",
        "body": f"Closes #{closes}",
        "state": state,
        "merged_at": merged_at,
        "html_url": f"https://github.com/D-sorganization/{repo}/pull/{number}",
    }
