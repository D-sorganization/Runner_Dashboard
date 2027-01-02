"""Staff runs in flight, shaped for the coordination views (issue #1229).

Reads the local run store plus a deadline-bounded peer fan-out
(``staff.fleet.fetch_peer_boards_bounded``) instead of the full
``aggregate_board`` (watchdog, spend and liveness merging), so the coordination
API stays inside its response deadline (#4619). Unreachable peers are reported
as warnings, never silently dropped.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from staff.runner import get_runner

from staff import fleet as staff_fleet

log = logging.getLogger("dashboard.coordination")

# Must stay below coordination.service.SESSION_RESPONSE_DEADLINE_SECONDS (15.0).
STAFF_RUNS_PEER_BUDGET_SECONDS = 3.0
_STAFF_SESSION_TTL = timedelta(hours=8)
_ISSUE_TARGET = re.compile(r"^#(\d+)$")
# Lanes-by-model identity (#5675). Contract: a key is present only when the run
# recorded a non-blank string for it, so rows without identity keep the legacy
# session shape and absent values are never guessed.
_IDENTITY_FIELDS = ("model", "reasoning", "effort", "surface")


def _recorded_identity(run: dict[str, Any]) -> dict[str, str]:
    """Explicit identity fields the run recorded, trimmed; unrecorded fields are omitted."""
    identity: dict[str, str] = {}
    for field in _IDENTITY_FIELDS:
        value = run.get(field)
        if isinstance(value, str) and value.strip():
            identity[field] = value.strip()
    return identity


def _row(run: dict[str, Any]) -> dict[str, Any]:
    target_ref = run.get("target_ref") if "target_ref" in run else run.get("target")
    row = {
        "id": run.get("id"),
        "role": run.get("role"),
        "provider": run.get("provider"),
        "machine": run.get("machine"),
        "repo": run.get("repo"),
        "target": target_ref,
        "status": run.get("status"),
        "started_at": run.get("started_at"),
        "source": "staff",
        **_recorded_identity(run),
    }
    expires = run.get("expires")
    if expires is not None and str(expires).strip():
        row["expires"] = expires
    return row


def _expires_from_started(started_at: str | None) -> str:
    if not started_at:
        return (datetime.now(UTC) + _STAFF_SESSION_TTL).isoformat().replace("+00:00", "Z")
    text = started_at.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        start = datetime.fromisoformat(text)
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
    except ValueError:
        return (datetime.now(UTC) + _STAFF_SESSION_TTL).isoformat().replace("+00:00", "Z")
    return (start + _STAFF_SESSION_TTL).isoformat().replace("+00:00", "Z")


def staff_run_as_session(run: dict[str, Any]) -> dict[str, Any]:
    """Map a staff run summary into a board-compatible session row (#4458)."""
    target = str(run.get("target") or run.get("target_ref") or "")
    issue = 0
    match = _ISSUE_TARGET.match(target)
    if match:
        issue = int(match.group(1))
    run_id = str(run.get("id") or "")
    return {
        "session": f"staff:{run_id}",
        "agent": str(run.get("role") or run.get("provider") or run_id),
        "role": run.get("role"),
        "provider": run.get("provider"),
        "machine": run.get("machine"),
        "repo": run.get("repo") or "",
        "issue": issue,
        "branch": "",
        "paths": [],
        "goals": {},
        "expires": run.get("expires") or _expires_from_started(str(run.get("started_at") or "")),
        "started_at": run.get("started_at"),
        "target": target,
        "status": run.get("status"),
        "source": "staff",
        **_recorded_identity(run),
    }


async def staff_runs(repo: str | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """``(runs, warnings)`` for every running/queued staff run fleet-wide, optionally only ``repo``."""
    try:
        runner = get_runner()
        active = await asyncio.to_thread(runner.store.active_runs)
        running = [r.to_dict() for r in active if r.status == "running"]
        queued = [r.to_dict() for r in active if r.status != "running"]
        boards, peer_warnings = await staff_fleet.fetch_peer_boards_bounded(
            {name: url for name, url in staff_fleet.peer_nodes().items() if name != runner.machine},
            STAFF_RUNS_PEER_BUDGET_SECONDS,
        )
        for board in boards.values():
            running.extend(board.get("running", []))
            queued.extend(board.get("queued", []))
    except Exception as exc:  # noqa: BLE001 — orthogonality: staff failure must not break coordination reads
        log.warning("coordination: staff runs unavailable: %s", exc)
        return [], [f"staff runs unavailable: {exc}"]
    rows = [_row(r) for r in [*running, *queued]]
    if repo:
        wanted = repo.casefold()
        rows = [r for r in rows if str(r["repo"] or "").casefold() == wanted]
    return rows, peer_warnings
