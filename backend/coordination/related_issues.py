"""Hub-injected related-issue awareness block for coding agents (#4947).

An agent working issue ``N`` should know when an open PR or another issue already
touches the path it is about to change, and must never treat a held item as a task.
The block is assembled from the one cached open-issues listing the job board already
uses; there is no per-PR ``/files`` fan-out and no upstream call from the worker.

Contracts:
- ``lookup`` waits at most ``DEFAULT_BUDGET_SECONDS`` for a cold listing and omits
  the block when that budget is missed.
- The renderer emits at most ``MAX_ITEMS`` lines and ``MAX_TOKENS`` estimated tokens.
- Held items (schedule holds, merge-shepherd labels, Sidekick) render direction-only
  with no body text; an unreadable holds list emits zero candidates and one line.
- Only the assigned issue is marked as the task. A second lookup in one session
  returns the header alone.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from coordination import issue_list_cache
from coordination.gh_cli import gh_api_json_all_etag
from coordination.job_filters import repo_schedule_holds
from coordination.merge_shepherd_holds import label_is_merge_shepherd_hold, pr_title_indicates_hold
from staff.holds import FAIL_CLOSED_HOLD_ID, Hold, HoldsList
from staff.standards_registry import estimate_tokens

MAX_ITEMS = 5
MAX_TOKENS = 250
DEFAULT_BUDGET_SECONDS = 0.5
SHORT_TITLE_CHARS = 80

DIRECTION_TEMPLATE = (
    "#{number} {title} — DIRECTION ONLY — not your task; do not edit, close, or reference in commits ({reason})"
)
ACTIVE_PR_TEMPLATE = "#{number} (open PR) touches {path}. Do not duplicate; note the overlap in your PR body."
FAIL_CLOSED_LINE = "holds unavailable, stay on assigned issue"
REVIEWER_PREPEND = "Reference only. Do not request scope expansion."

_session_counts: dict[str, int] = {}
_session_lock = threading.Lock()
_etags: dict[str, str] = {}
_last_good: dict[str, list[dict[str, Any]]] = {}


@dataclass(frozen=True)
class RelatedItem:
    """One rendered candidate; ``kind`` is ``held``, ``pr`` or ``issue``."""

    number: int
    title: str
    kind: str
    reason: str = ""
    path: str = ""


@dataclass(frozen=True)
class RelatedBlock:
    """The rendered block plus the candidates it kept."""

    assigned: int
    text: str
    items: tuple[RelatedItem, ...] = ()
    header_only: bool = False
    holds_readable: bool = True


def reset() -> None:
    """Forget per-session counters and ETag/last-good state (tests)."""
    with _session_lock:
        _session_counts.clear()
    _etags.clear()
    _last_good.clear()


def header(assigned: int, *, out_of_scope: bool = False) -> str:
    if out_of_scope:
        return (
            f"Assigned: #{assigned}. New path outside the original scope. "
            f"Confirm it is required for #{assigned} or revert."
        )
    return f"Assigned: #{assigned}."


def lookup(
    *,
    repo_full: str,
    assigned: int,
    session: str = "",
    changed_paths: Sequence[str] = (),
    reviewer: bool = False,
    out_of_scope: bool = False,
    holds: Sequence[Hold] | None = None,
    holds_readable: bool | None = None,
    loader: Callable[[], list[dict[str, Any]]] | None = None,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
) -> RelatedBlock:
    """Return the capped related-work block for ``assigned`` in ``repo_full``.

    Pre: ``assigned`` is positive and ``repo_full`` is ``owner/name``.
    Post: a second call for the same non-empty ``session`` returns the header only;
    a budget miss or unreadable listing returns no candidates.
    """
    if assigned <= 0 or repo_full.count("/") != 1:
        raise ValueError("lookup needs owner/name and a positive assigned issue")

    if session and _already_looked_up(session):
        return RelatedBlock(assigned=assigned, text=header(assigned), header_only=True)

    short_repo = repo_full.split("/", 1)[1]
    if holds is None:
        holds, readable = repo_schedule_holds(short_repo, HoldsList())
    else:
        readable = holds_readable if holds_readable is not None else not any(h.id == FAIL_CLOSED_HOLD_ID for h in holds)
        holds = [h for h in holds if h.kind == "schedule"]

    if not readable:
        return RelatedBlock(assigned=assigned, text=FAIL_CLOSED_LINE, holds_readable=False)

    issues, _complete = issue_list_cache.read_related(
        repo_full,
        loader or _default_loader(repo_full),
        budget_seconds=budget_seconds,
    )
    if not issues:
        return RelatedBlock(assigned=assigned, text="")

    block = render_block(
        assigned=assigned,
        issues=issues,
        changed_paths=changed_paths,
        holds=holds,
        reviewer=reviewer,
        out_of_scope=out_of_scope,
    )
    return block


def render_block(
    *,
    assigned: int,
    issues: Sequence[dict[str, Any]],
    changed_paths: Sequence[str] = (),
    holds: Sequence[Hold] = (),
    reviewer: bool = False,
    out_of_scope: bool = False,
) -> RelatedBlock:
    """Render at most ``MAX_ITEMS`` candidates, stopping before ``MAX_TOKENS``.

    Pre: ``issues`` is the open-issues listing; ``assigned`` may appear in it.
    Post: the assigned issue is never a candidate; held items carry no body text.
    """
    hold_text = {hold.id: hold.text for hold in holds}
    ranked: list[tuple[int, int, RelatedItem, str]] = []
    for raw in issues:
        number = int(raw.get("number") or 0)
        if number <= 0 or number == assigned or str(raw.get("state", "open")).casefold() != "open":
            continue
        title = _short_title(str(raw.get("title") or ""))
        path = _matched_path(raw, changed_paths)
        held, reason = _held_reason(raw, hold_text)
        if not path and not held and not _references(raw, assigned):
            continue
        if held:
            item = RelatedItem(number=number, title=title, kind="held", reason=reason)
            line = DIRECTION_TEMPLATE.format(number=number, title=title, reason=reason)
        elif raw.get("pull_request"):
            item = RelatedItem(number=number, title=title, kind="pr", path=path)
            line = ACTIVE_PR_TEMPLATE.format(number=number, path=path)
        else:
            item = RelatedItem(number=number, title=title, kind="issue", path=path)
            line = f"#{number} {title} (open issue; related context only)"
        ranked.append((0 if held else 1, number, item, line))

    ranked.sort(key=lambda entry: (entry[0], entry[1]))
    head = header(assigned, out_of_scope=out_of_scope)
    lines = [head]
    kept: list[RelatedItem] = []
    for _priority, _number, item, line in ranked:
        if len(kept) >= MAX_ITEMS:
            break
        if estimate_tokens("\n".join([*lines, line])) > MAX_TOKENS:
            break
        lines.append(line)
        kept.append(item)

    if reviewer:
        lines.insert(0, REVIEWER_PREPEND)
    return RelatedBlock(assigned=assigned, text="\n".join(lines), items=tuple(kept))


def prompt_block(repo_full: str, assigned: int, *, reviewer: bool = False) -> str:
    """Block for the planning prompt; empty when there is nothing relevant to show."""
    if not repo_full or assigned <= 0:
        return ""
    block = lookup(repo_full=repo_full, assigned=assigned, reviewer=reviewer)
    return block.text if block.items else ""


def _already_looked_up(session: str) -> bool:
    with _session_lock:
        seen = _session_counts.get(session, 0)
        _session_counts[session] = seen + 1
        return seen > 0


def _default_loader(repo_full: str) -> Callable[[], list[dict[str, Any]]]:
    key = repo_full.casefold()

    def load() -> list[dict[str, Any]]:
        etag, body = gh_api_json_all_etag(f"/repos/{repo_full}/issues?state=open", _etags.get(key))
        if body is None:
            return _last_good.get(key, [])
        if etag:
            _etags[key] = etag
        _last_good[key] = body
        return body

    return load


def _held_reason(raw: dict[str, Any], hold_text: dict[str, str]) -> tuple[bool, str]:
    labels = [str(label.get("name") if isinstance(label, dict) else label) for label in raw.get("labels") or []]
    lowered = [label.strip().casefold() for label in labels]
    if any("sidekick" in label for label in lowered):
        return True, "sidekick packaging hold"
    if pr_title_indicates_hold(str(raw.get("title") or "")):
        return True, "hold"
    for folded in lowered:
        if label_is_merge_shepherd_hold(folded):
            return True, folded
        if folded.startswith("hold:"):
            hold_id = folded.split(":", 1)[1]
            return True, hold_text.get(hold_id) or f"hold: {hold_id}"
    return False, ""


def _references(raw: dict[str, Any], assigned: int) -> bool:
    blob = f"{raw.get('title') or ''}\n{raw.get('body') or ''}"
    return f"#{assigned}" in blob


def _matched_path(raw: dict[str, Any], changed_paths: Sequence[str]) -> str:
    blob = "\n".join(
        [
            str(raw.get("title") or ""),
            str(raw.get("body") or ""),
            " ".join(str(path) for path in raw.get("paths") or []),
        ]
    ).casefold()
    for path in changed_paths:
        needle = str(path).strip().casefold()
        if needle and needle in blob:
            return str(path)
    return ""


def _short_title(title: str, *, limit: int = SHORT_TITLE_CHARS) -> str:
    collapsed = " ".join(title.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"
