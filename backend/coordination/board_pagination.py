"""Board comment pagination and replay (issue #2824); envelope grammar lives in board_envelope (#4792)."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from coordination.board_degraded_reads import custody_blocking_warnings
from coordination.board_envelope import (  # noqa: F401  (re-exported: this was the import path pre-#4792)
    MAX_EVENT_BYTES,
    _parse_comment_envelope,
    _validate_envelope,
    envelope_custody,
    uncertain_release_session,
)
from coordination.board_route import BoardConfigUnavailable, load_board_config, unavailable_board_read
from coordination.gh_cli import gh_api_json
from coordination.lease_expiry import is_expired
from staff.workspace import rm_root

BOARD_COMMENT_LIMIT, BOARD_PAGE_SIZE, BOARD_MAX_PAGES = 1000, 100, 100
# Predecessors only need the presence/claim TTL window (RM uses MAX_PAGES=10 per issue).
BOARD_PREDECESSOR_MAX_PAGES = 10
PRESENCE_TTL_HOURS = 8
_PREDECESSOR_TRUNCATION = (
    "predecessor read capped at {max_pages} pages inside the {ttl_h}h presence TTL; "
    "older binding history may be missing"
)
_last_predecessor_warnings: list[str] = []
SESSION_KEYS = ("session", "agent", "repo", "issue", "branch", "paths", "goals", "expires", "at")
BoardPageFetcher = Callable[[int, int], list[dict[str, Any]]]


def _session(raw: dict[str, Any]) -> dict[str, Any]:
    return {**{k: raw.get(k) for k in SESSION_KEYS}, "source": "board"}


def _may_bind(
    owners: dict[str, tuple[str, str]],
    released: set[str],
    env: dict[str, Any],
    owner: tuple[str, str],
) -> bool:
    """Whether ``env`` is consistent with the session's existing binding (RM #3063 / #4624).

    Pre: ``owners`` and ``released`` are the replay maps for bound authors and sessions freed
    by an earlier ``release``. Post: returns ``True`` when the event may advance replay state —
    exact owner match, or a new ``presence`` from the same author after ``release``.
    """
    current = owners[str(env["session"])]
    if current == owner:
        return True
    return str(env["kind"]) == "presence" and str(env["session"]) in released and current[1] == owner[1]


def _apply_event(env: dict[str, Any], author: str, ref_now: datetime, st: dict[str, Any]) -> None:
    sess, repo, kind, owner = str(env["session"]), str(env["repo"]), str(env["kind"]), (str(env["repo"]), author)
    owners, active, messages, acks, released = (
        st["owners"],
        st["active"],
        st["messages"],
        st["acks"],
        st["released"],
    )
    unexp = kind == "presence" and not is_expired(env["expires"], now=ref_now.timestamp())
    if sess in owners and not _may_bind(owners, released, env, owner):
        st["replay_w"].append(w := f"Rejected identity change for {sess}")
        st["rejected"].setdefault(sess, []).append(w)
        if kind == "presence" and unexp:
            st["live_c"].append(w)
        return
    if kind == "presence":
        owners[sess] = owner
        released.discard(sess)
        if unexp:
            active[sess] = _session(env)
        else:
            active.pop(sess, None)
    elif sess not in owners:
        st["replay_w"].append(w := f"Rejected unregistered sender {sess}")
        st["rejected"].setdefault(sess, []).append(w)
    elif kind == "release":
        released.add(sess)
        active.pop(sess, None)
    elif kind == "message":
        messages.append(env)
    elif kind == "ack":
        mid, r_cf = str(env.get("message_id") or ""), repo.casefold()
        for m in messages:
            if m.get("id") == mid and str(m.get("repo", "")).casefold() == r_cf and m.get("recipient") in {sess, "*"}:
                acks.add((sess, mid))


def _read_predecessor_comments(
    repo: str, issue: int, since_p: str, per_page: int, max_pages: int
) -> list[dict[str, Any]]:
    """Bounded TTL-window read for a retired board; truncation is advisory only."""
    global _last_predecessor_warnings
    res: list[dict[str, Any]] = []
    for pp in range(1, max_pages + 1):
        b = gh_api_json(f"/repos/{repo}/issues/{issue}/comments?per_page={per_page}&page={pp}&since={since_p}")
        if not isinstance(b, list):
            raise RuntimeError(f"Predecessor issue {issue} returned non-list comments payload")
        res.extend(b)
        if len(b) < per_page:
            break
        if pp == max_pages and len(b) >= per_page:
            _last_predecessor_warnings.append(
                f"Board #{issue}: {_PREDECESSOR_TRUNCATION.format(max_pages=max_pages, ttl_h=PRESENCE_TTL_HOURS)}"
            )
            break
    return res


def board_config() -> tuple[str, int, int, list[int]]:
    """Return ``(repo, issue, window_days, predecessors)`` using this module's ``rm_root``."""
    return load_board_config(rm_root())


def default_board_page_fetcher(page: int, per_page: int) -> list[dict[str, Any]]:
    repo, issue, days, preds = board_config()
    if page == 0:
        global _last_predecessor_warnings
        _last_predecessor_warnings = []
        since_p = (datetime.now(UTC) - timedelta(hours=PRESENCE_TTL_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        res: list[dict[str, Any]] = []
        for p in preds[-3:]:
            res.extend(_read_predecessor_comments(repo, p, since_p, per_page, BOARD_PREDECESSOR_MAX_PAGES))
        return res
    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = gh_api_json(f"/repos/{repo}/issues/{issue}/comments?per_page={per_page}&page={page}&since={since}")
    if not isinstance(data, list):
        raise RuntimeError(f"Board issue {issue} page {page} returned non-list comments payload")
    return data


def _is_replay_warning(w: str) -> str | None:
    for p in ("Rejected identity change for ", "Rejected unregistered sender "):
        if w.startswith(p):
            return w[len(p) :].strip()
    return None


def _paginate_pages(
    fetch_page: BoardPageFetcher, per_page: int, max_pages: int, ref_now: datetime, st: dict[str, Any]
) -> tuple[bool, int]:
    seen, total, pages = set(), 0, [0] if fetch_page is default_board_page_fetcher else []
    pages.extend(range(1, max(1, max_pages) + 1))
    for page in pages:
        try:
            batch = fetch_page(page, per_page)
        except Exception as exc:  # noqa: BLE001
            st["read_w"].append(f"Board comment pagination failed on page {page}: {exc}")
            return False, total
        if not isinstance(batch, list):
            st["read_w"].append(f"Board comment page {page} returned invalid payload")
            return False, total
        total += len(batch) if page > 0 else 0
        if page == 0:
            st["replay_w"].extend(w for w in _last_predecessor_warnings if w not in st["replay_w"])
        for c in batch:
            if isinstance(c, dict):
                if re.fullmatch(r"\s*<!--\s*agent-message\s+v1\s*-->\s*", str(c.get("body") or "")):
                    st["replay_w"].append(f"Skipped marker-only coordination comment {c.get('id', 'unknown')}")
                    continue
                env, author, err = _parse_comment_envelope(c)
                if err:
                    st["read_w"].append(err)
                    if (skipped := uncertain_release_session(c)) is not None:
                        st["release_uncertain"].add(skipped)
                elif env and author and (eid := str(env["id"])) not in seen:
                    seen.add(eid)
                    _apply_event(env, author, ref_now, st)
        if page > 0 and len(batch) < per_page:
            return True, total
    st["read_w"].append(f"Board page limit ({max_pages} pages) reached; view is incomplete")
    return False, total


def _conflicts_for(s: str, active: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    if not (own := active.get(s)):
        return []
    res, own_repo = [], str(own.get("repo", "")).casefold()
    for k, oth in active.items():
        if k == s or str(oth.get("repo", "")).casefold() != own_repo:
            continue
        p = [f"{a} ↔ {b}" for a in own.get("paths") or [] for b in oth.get("paths") or [] if (ac := a.casefold()) == (bc := b.casefold()) or ac.startswith(bc + "/") or bc.startswith(ac + "/")]  # noqa: E501  # fmt: skip
        og = oth.get("goals") or {}
        g = [f"{gk}: {gv} ↔ {og[gk]}" for gk, gv in (own.get("goals") or {}).items() if gk in og and gv != og[gk]]
        if p or g:
            res.append({"session": k, "agent": oth.get("agent"), "issue": oth.get("issue"), "branch": oth.get("branch"), "paths": p, "goals": g})  # noqa: E501  # fmt: skip
    return res


def _filter_coordination(
    session: str | None, active: dict[str, dict[str, Any]], messages: list[dict[str, Any]], acks: set[tuple[str, str]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if session is not None:
        own_repo = str(active[session].get("repo", "")).casefold() if session in active else None
        out_m = [m for m in messages if own_repo and str(m.get("repo", "")).casefold() == own_repo and m.get("session") != session and m.get("recipient") in {session, "*"} and (session, m.get("id")) not in acks]  # noqa: E501  # fmt: skip
        return out_m, _conflicts_for(session, active)
    out_m = [m for m in messages if m.get("recipient") == "*" or (m.get("recipient") in active and (m.get("recipient"), m.get("id")) not in acks)]  # noqa: E501  # fmt: skip
    raw_c = [c for s in active for c in _conflicts_for(s, active)]
    return out_m, [c for i, c in enumerate(raw_c) if c not in raw_c[:i]]


def paginate_board_comments(
    fetch_page: BoardPageFetcher, *, per_page: int = BOARD_PAGE_SIZE, max_pages: int = BOARD_MAX_PAGES,
    now: datetime | None = None, session: str | None = None,
) -> dict[str, Any]:  # fmt: skip
    """Paginate the configured coordination board and replay its comments.

    Post: a missing RM config returns ``available: False`` and does not fetch comments.
    ``complete`` clears when pages finished and no custody-blocking warning remains; an
    informational malformed comment stays in ``read_warnings`` without failing the read (#4792).
    """
    if fetch_page is default_board_page_fetcher:
        try:
            board_config()
        except BoardConfigUnavailable as exc:
            return unavailable_board_read(str(exc))
    st: dict[str, Any] = {
        "active": {}, "owners": {}, "released": set(), "messages": [], "acks": set(),
        "replay_w": [], "live_c": [], "read_w": [], "rejected": {}, "release_uncertain": set(),
    }  # fmt: skip
    done, total = _paginate_pages(fetch_page, per_page, max_pages, now or datetime.now(UTC), st)
    for s in st["active"]:
        st["live_c"].extend(st["rejected"].get(s, []))
    act_c = list(dict.fromkeys(st["live_c"]))
    rw, rep = list(dict.fromkeys(st["read_w"])), list(dict.fromkeys(st["replay_w"]))
    out_m, out_c = _filter_coordination(session, st["active"], st["messages"], st["acks"])
    return {
        "available": True, "complete": done and not custody_blocking_warnings(rw), "pages_complete": done,
        "degraded_history": bool(rep), "read_warnings": rw, "replay_warnings": rep, "active_conflicts": act_c,
        "comment_limit_exceeded": not done and total >= BOARD_COMMENT_LIMIT, "comment_count": total,
        "sessions": list(st["active"].values()), "messages": out_m, "conflicts": out_c,
        "release_uncertain_sessions": sorted(st["release_uncertain"]),
        "warnings": list(dict.fromkeys([*rw, *rep])),
    }  # fmt: skip


def _merge_paginated(data: dict[str, Any], pag: dict[str, Any]) -> dict[str, Any]:
    if pag.get("available") is False:
        return unavailable_board_read(str(pag.get("reason") or "coordination board unavailable"))
    done, pw = bool(pag.get("pages_complete", pag.get("complete", False))), pag.get
    sess = pw("sessions", []) if done else [_session(s) for s in data.get("sessions") or [] if isinstance(s, dict)]
    live_names = {str(s.get("session")) for s in sess if isinstance(s, dict)}
    raw_rw = [str(w) for w in data.get("read_warnings") or []]
    rep = [str(w) for w in data.get("replay_warnings") or []]
    act = [str(w) for w in data.get("active_conflicts") or []]
    if "read_warnings" not in data and "replay_warnings" not in data and "active_conflicts" not in data:
        for w in (str(x) for x in data.get("warnings") or []):
            if (r_sess := _is_replay_warning(w)) is not None:
                rep.append(w)
                if r_sess in live_names:
                    act.append(w)
            else:
                raw_rw.append(w)
    lim = ("page limit", "comment limit", "comment-limit")
    rw = [w for w in raw_rw if not (done and any(k in w.lower() for k in lim))] + list(pw("read_warnings", []))
    all_rw, all_rep = list(dict.fromkeys(rw)), list(dict.fromkeys(rep + list(pw("replay_warnings", []))))
    all_act = list(dict.fromkeys(act + list(pw("active_conflicts", []))))
    msgs = list(pw("messages") or []) if (done and "messages" in pag) else list(data.get("messages") or [])
    confs = list(pw("conflicts") or []) if (done and "conflicts" in pag) else list(data.get("conflicts") or [])
    uncertain = [str(item) for item in data.get("release_uncertain_sessions") or []]
    uncertain += [str(item) for item in pw("release_uncertain_sessions") or []]
    return {
        "available": True,
        "complete": done and not custody_blocking_warnings(all_rw) and all(_is_replay_warning(w) for w in all_act),
        "degraded_history": bool(pw("degraded_history")) or bool(all_rep),
        "read_warnings": all_rw, "replay_warnings": all_rep, "active_conflicts": all_act,
        "comment_limit_exceeded": not done, "comment_count": pw("comment_count", data.get("comment_count", 0)),
        "sessions": sess, "messages": msgs, "conflicts": confs,
        "release_uncertain_sessions": list(dict.fromkeys(uncertain)),
        "warnings": list(dict.fromkeys([*all_rw, *all_rep])),
    }  # fmt: skip
