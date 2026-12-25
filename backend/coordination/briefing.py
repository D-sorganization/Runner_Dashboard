"""The pre-work briefing: one call an agent makes before starting (issue #1229).

Composes what already exists — priorities (when the sibling ``priorities``
package is installed), active holds, board sessions and staff runs in the
repo, the claim protocol and the fleet rules — without owning any of it.
Every part degrades independently; a failing part adds a warning.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
from typing import Any

from coordination import board
from coordination.service import now_iso
from coordination.staff_view import staff_runs
from staff.friction_store import open_counts
from staff.scheduler import get_scheduler
from staff.standards_registry import load_fleet_standards

log = logging.getLogger("dashboard.coordination")

PRIORITY_LIMIT = 5
CLAIMS_HINT = (
    "Before editing: GET /api/coordination/claims?repo=&issue= then POST /api/coordination/claims "
    "{repo, issue, agent, session}; 409 means another agent holds it — pick other work. When done, "
    "POST /api/coordination/claims/release {repo, issue, agent, session, lease_token}; a lane release must "
    "name the lease_token its claim minted — omitting it is a 422 (#5278). Register presence with "
    "POST /api/coordination/presence and read GET /api/coordination/inbox?session= at each checkpoint. "
    "Before opening a PR: GET /api/coordination/pr-duplicates?repo=&issue=&branch= and iterate the twin it names "
    "instead of opening a second one (#4966). After your PR merges, POST /api/coordination/pr-duplicates/supersede "
    "{repo, merged_pr} closes the siblings that merge superseded."
)
JOBS_HINT = (
    "Find unassigned fleet work on GET /api/coordination/jobs (Fleet Command job board or this briefing's "
    "endpoints.jobs). Claim with POST /api/coordination/jobs/claim, release with POST /api/coordination/jobs/release, "
    "heartbeat with POST /api/coordination/jobs/heartbeat when needed; never bypass holds or the job-board filters."
)
ENDPOINTS = {
    "briefing": "GET /api/coordination/briefing?repo=&agent=",
    "sessions": "GET /api/coordination/sessions?repo=",
    "inbox": "GET /api/coordination/inbox?session=&repo=",
    "presence": "POST /api/coordination/presence",
    "presence_release": "POST /api/coordination/presence/release",
    "messages": "POST /api/coordination/messages",
    "messages_ack": "POST /api/coordination/messages/ack",
    "claims": "GET|POST /api/coordination/claims",
    "claims_release": "POST /api/coordination/claims/release",
    "pr_duplicates": "GET /api/coordination/pr-duplicates?repo=&issue=&branch=",
    "pr_supersede": "POST /api/coordination/pr-duplicates/supersede",
    "jobs": "GET /api/coordination/jobs?repo=&limit=&include_excluded=",
    "jobs_releases": "GET /api/coordination/jobs/releases?since=&limit=",
    "priorities": "GET /api/priorities",
    "staff": "GET /api/staff/summary",
    "friction": "GET|POST /api/v1/fleet/friction",
    "owner_questions": "GET|POST /api/v1/fleet/owner-questions",
    "brief": "GET /api/v1/fleet/brief?repo=&limit=&format=json|markdown",
    "fleet_efficiency": "GET /api/coordination/fleet-efficiency",
    "overload": "GET /api/v1/fleet/overload?repo=&open_count_threshold=",
    "activity_checkins": "POST /api/v1/activity/checkins",
    "activity_context": "GET /api/v1/activity/context?repo=&budget_tokens=",
}


async def _priorities(limit: int) -> tuple[list[Any], list[str]]:
    """``priorities.service.top_priorities(limit)`` when that module exists; ``[]`` otherwise."""
    try:
        module = importlib.import_module("priorities.service")
    except ImportError:
        return [], []
    loader = getattr(module, "top_priorities", None)
    if loader is None:
        return [], []
    try:
        result = loader(limit)
        if inspect.isawaitable(result):
            result = await result
        return list(result or []), []
    except Exception as exc:  # noqa: BLE001 — orthogonality: priorities failure must not break the briefing
        log.warning("coordination: priorities unavailable: %s", exc)
        return [], [f"priorities unavailable: {exc}"]


def _holds() -> tuple[list[dict[str, Any]], list[str]]:
    try:
        return [h.to_dict() for h in get_scheduler().holds.load() if h.active], []
    except Exception as exc:  # noqa: BLE001
        log.warning("coordination: holds unavailable: %s", exc)
        return [], [f"holds unavailable: {exc}"]


def _activity_context(repo: str | None) -> tuple[dict[str, Any], list[str]]:
    try:
        from activity import get_activity_store  # noqa: PLC0415
        from activity_context import build_activity_context  # noqa: PLC0415

        return build_activity_context(get_activity_store(), repo=repo).model_dump(mode="json"), []
    except Exception as exc:  # noqa: BLE001
        log.warning("coordination: activity_context unavailable: %s", exc)
        return {"status": "unavailable", "available": False, "reason": str(exc)}, [
            f"activity_context unavailable: {exc}"
        ]


async def build_briefing(repo: str | None, agent: str | None) -> dict[str, Any]:
    """Everything an agent should know before starting in ``repo`` (all repos when None)."""
    priorities, w_priorities = await _priorities(PRIORITY_LIMIT)
    holds, w_holds = await asyncio.to_thread(_holds)
    activity_ctx, w_activity = await asyncio.to_thread(_activity_context, repo)
    board_view = await asyncio.to_thread(board.read_sessions, repo)
    runs, w_runs = await staff_runs(repo)
    standards = load_fleet_standards()
    standards_warnings: list[str] = []
    if standards.source_path == "<builtin>":
        standards_warnings.append(f"Fleet standards resolved to <builtin> fallback ({standards.pin})")
    board_warnings = list(board_view.get("warnings", []))
    if not board_view["available"]:
        board_warnings.append(f"board unavailable: {board_view.get('reason', '')}")
    return {
        "generated_at": now_iso(),
        "repo": repo,
        "agent": agent,
        "priorities": priorities,
        "holds": holds,
        "activity_context": activity_ctx,
        "sessions": board_view["sessions"],
        "board_available": board_view["available"],
        "staff_runs": runs,
        "claims_hint": CLAIMS_HINT,
        "jobs_hint": JOBS_HINT,
        "standards_pin": standards.pin,
        "standards_source": standards.source_path,
        "standards_version": standards.version,
        "rules": [standards.body],
        "endpoints": ENDPOINTS,
        "fleet_open": open_counts(),
        "warnings": [*w_priorities, *w_holds, *w_activity, *board_warnings, *w_runs, *standards_warnings],
    }
