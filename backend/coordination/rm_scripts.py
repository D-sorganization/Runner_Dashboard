"""Run Repository_Management scripts as subprocesses — the one helper (issue #1229).

RM code is never imported: every call is ``<STAFF_RM_PYTHON> -m scripts.<name>
...`` with ``cwd`` = the RM checkout located by ``staff.workspace.rm_root``.
Shared by the staff lease ritual (``staff.lease``) and the coordination API.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import graceful_shutdown
from staff.workspace import rm_root

DEFAULT_TIMEOUT = 120
# One board READ must not outlive the deadline of the endpoint that joins on it
# (coordination.service.SESSION_RESPONSE_DEADLINE_SECONDS, 15 s). DEFAULT_TIMEOUT is ~8x that, so a
# stalled GitHub round-trip kept a worker hostage long after every caller had already answered -- the
# threadpool exhaustion behind the 35 s lane stalls (#4702). Writes keep DEFAULT_TIMEOUT: killing
# ``gh api`` after GitHub accepted the comment turns a delivered LANE_EVENT into a duplicate retry.
READ_TIMEOUT_SECONDS = 15.0
RM_MISSING = "Repository_Management checkout not found (set STAFF_RM_ROOT)"


@dataclass(frozen=True)
class ScriptResult:
    """Outcome of one RM script call. ``rc == 130`` means it could not run or timed out."""

    rc: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        """stdout and stderr combined, for logs and run events."""
        return (self.stdout + self.stderr).strip()

    @property
    def timed_out(self) -> bool:
        """True when the script was killed at its timeout, as opposed to never having started.

        ``run_argv`` maps both ``OSError`` and ``TimeoutExpired`` to rc 130, so the rc alone cannot
        tell an unreachable RM checkout from a slow one. Only the second is retryable (#4702).
        """
        return self.rc == 130 and "timed out" in self.stderr.casefold()

    def json(self) -> dict[str, Any] | None:
        """The JSON object the script printed (whole stdout, else its last JSON line), or None."""
        text = self.stdout.strip()
        candidates = [text, *reversed(text.splitlines())] if text else []
        for chunk in candidates:
            try:
                data = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
        return None

    def failure(self) -> str:
        """Short human reason for a failed call (``error``, else RM's ``errors`` list, else stderr tail, else rc)."""
        data = self.json() or {}
        if data.get("error"):
            return str(data["error"])
        if isinstance(data.get("errors"), list) and data["errors"]:
            return "; ".join(str(e) for e in data["errors"])
        tail = self.output[-300:]
        return tail or f"exit code {self.rc}"


def python_for_rm() -> str:
    return os.environ.get("STAFF_RM_PYTHON") or shutil.which("python3") or shutil.which("python") or "python"


def _find_fleet_gh_wrapper_dir(env: dict[str, str] | None = None) -> Path | None:
    e = env if env is not None else os.environ
    if "FLEET_GH_BIN" in e:
        candidate = Path(e["FLEET_GH_BIN"]).expanduser()
        if candidate.is_file():
            return candidate.parent
    if "FLEET_GH_WRAPPER_DIR" in e:
        candidate_dir = Path(e["FLEET_GH_WRAPPER_DIR"]).expanduser()
        if (candidate_dir / "gh").is_file():
            return candidate_dir
        return None
    for candidate_dir in (
        Path.home() / ".local" / "bin",
        Path.home() / ".claude" / "fleet-gh" / "bin",
    ):
        if (candidate_dir / "gh").is_file():
            return candidate_dir
    return None


def _rm_env() -> dict[str, str]:
    """Build subprocess env for RM scripts (Design by Contract).

    Post: returned mapping is a copy of ``os.environ`` except ``GH_TOKEN`` and
    ``GITHUB_TOKEN`` are removed when their values are not GitHub App installation
    tokens (prefix ``ghs_``). When ``FLEET_GH_WRAPPER_DIR``, ``FLEET_GH_BIN``,
    or a default fleet gh wrapper exists, that directory is prepended to
    ``PATH`` and ``FLEET_GH_APP`` defaults to ``general`` if unset.
    Token values are never logged or exposed elsewhere.
    """
    env = dict(os.environ)
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = env.get(key)
        if value is not None and not value.startswith("ghs_"):
            del env[key]
    wrapper_dir = _find_fleet_gh_wrapper_dir(env)
    if wrapper_dir is not None:
        env["PATH"] = str(wrapper_dir) + os.pathsep + env.get("PATH", "")
        env.setdefault("FLEET_GH_APP", "general")
    return env


def run_argv(argv: list[str], cwd: Path, timeout: float = DEFAULT_TIMEOUT) -> ScriptResult:
    """One tracked RM-script subprocess; the #4750 shutdown sweep can end it early.

    Popen instead of ``subprocess.run`` so the child's pid is reachable while it
    runs: on POSIX it leads its own session, letting the sweep (or the timeout
    kill) take the script and its ``gh`` grandchildren down together, which is
    what releases the calling thread before systemd's TimeoutStopSec.
    """
    popen_kwargs: dict[str, Any] = {}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_rm_env(),
            **popen_kwargs,
        )  # noqa: S603
    except OSError as exc:
        return ScriptResult(130, "", str(exc))
    graceful_shutdown.track_process(proc)
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            graceful_shutdown.kill_process_tree(proc)
            return ScriptResult(130, "", str(exc))
        return ScriptResult(proc.returncode, stdout or "", stderr or "")
    finally:
        graceful_shutdown.untrack_process(proc)


def run_module(module: str, *args: str, root: Path | None = None, timeout: float = DEFAULT_TIMEOUT) -> ScriptResult:
    """Run ``scripts.<module>`` in the RM checkout. Pre: ``root`` or a discoverable checkout.

    ``timeout`` bounds how long the caller keeps a worker hostage: reads pass the coordination
    read budget, writes keep ``DEFAULT_TIMEOUT`` because interrupting a board write mid-flight is
    how a LANE_EVENT is lost with the delivery already committed (#4702).
    """
    root = root or rm_root()
    if root is None:
        return ScriptResult(127, "", RM_MISSING)
    started = time.monotonic()
    result = run_argv([python_for_rm(), "-m", f"scripts.{module}", *args], cwd=root, timeout=timeout)
    from coordination import claim_telemetry  # noqa: PLC0415 — deferred: keep rm_scripts import-light

    claim_telemetry.record_rm_subprocess(module, time.monotonic() - started, timed_out=result.rc == 130)
    return result
