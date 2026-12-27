"""Claims read model: hub-side GitHub claims mirror with webhook ingest (#4596, epic #4594).

``claim_state`` SQLite is a CAS acquisition guard, not this mirror: every row here
carries ``source`` (webhook | reconcile), a monotonic per-row ``version`` and the
GitHub-side ``as_of`` of the fact, so a consumer (#4597) can reason about freshness.

DbC invariants:

* :func:`parse_claim_event` — pre: payload decoded from a signature-verified
  delivery. Post: every event names a repository of ``org``; nothing is written.
* :meth:`ClaimsMirrorStore.apply` — post: returns ``stale`` iff a strictly older
  ``as_of`` is already stored (reorder tolerance); an identical re-apply is
  ``unchanged`` and writes nothing (idempotent, replay-safe).
* :func:`reconcile_once` — post: the cursor advanced only when every configured
  repo page was read and applied; a failure leaves it at the last good value so
  the next cycle re-reads the same window (at-least-once; ``apply`` dedupes).

Transport (AC-5): ingress is a GitHub App webhook delivered through an
authenticated relay; this module verifies the App's ``X-Hub-Signature-256``
(``GITHUB_WEBHOOK_SECRET``) and never trusts Funnel or smee. Whether the relay
itself is the managed service or self-hosted is Dieter's open decision on
#4596 — both front the same HMAC'd body/headers, so the ingest contract here
does not change either way. ``gh`` stays off the request path: it is used only
by the background reconcile.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from coordination.claim_keys import require_issue_number
from coordination.lease_expiry import is_stale_event
from dashboard_config import ORG

log = logging.getLogger("dashboard.coordination.claims_mirror")

SOURCE_WEBHOOK = "webhook"
SOURCE_RECONCILE = "reconcile"
CLAIM_PREFIX = "claim:"
LAG_BUDGET_ENV = "CLAIMS_MIRROR_LAG_ALERT_S"
FAILURE_BUDGET_ENV = "CLAIMS_MIRROR_FAILURE_ALERT"
RECONCILE_REPOS_ENV = "CLAIMS_MIRROR_REPOS"
INITIAL_LOOKBACK_ENV = "CLAIMS_MIRROR_INITIAL_LOOKBACK_S"
DEFAULT_LAG_BUDGET_S = 900.0
DEFAULT_FAILURE_BUDGET = 3
DEFAULT_INITIAL_LOOKBACK_S = 86_400.0
#: Re-read margin so a boundary-second event between two passes is never lost.
RECONCILE_OVERLAP_S = 120.0

# Anchored like RM agent_coordination: only a comment whose first non-blank
# line is the header is a lease; a quoted block can never forge one (#1708).
_LEASE_BLOCK_RE = re.compile(
    r"<!--\s*agent-lease v1\s*-->[ \t]*\r?\n\s*```yaml\s*(?P<body>.*?)```",
    re.DOTALL,
)
_RELEASE_V2_RE = re.compile(
    r"<!--\s*agent-lease v2 release\s*-->[ \t]*\r?\n\s*```json\s*(?P<body>\{.*?\})\s*```",
    re.DOTALL,
)
_RELEASE_V1_RE = re.compile(r"<!--\s*agent-lease v1 release\s*-->\s*Agent `(?P<agent>[a-z-]+)` releasing lease:")
_YAML_KV_RE = re.compile(r"^\s*(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(?P<value>.+?)\s*$", re.MULTILINE)
_CLOSING_ISSUE_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[:\s]*(?:[\w.-]+/[\w.-]+)?#(\d+)", re.I)


@dataclass(frozen=True)
class ClaimEvent:
    """One claim-state fact from GitHub for ``repo#issue`` (bare repo name)."""

    repo: str
    issue: int
    agent: str
    session: str
    held: bool
    as_of: float

    def __post_init__(self) -> None:
        if not self.repo:
            raise ValueError("ClaimEvent needs a repo")
        require_issue_number(self.issue)
        if not math.isfinite(self.as_of):
            raise ValueError("ClaimEvent.as_of must be a finite epoch")


def _epoch(iso: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _identity(payload: dict[str, Any], org: str) -> str:
    """Bare repo name when the delivery is from ``org``, else ``""`` (nothing to mirror)."""
    repo = payload.get("repository") or {}
    owner = str((repo.get("owner") or {}).get("login") or "")
    name = str(repo.get("name") or "")
    return name if name and owner.lower() == org.lower() else ""


def _yaml_fields(block: str) -> dict[str, str]:
    return {m.group("key"): m.group("value") for m in _YAML_KV_RE.finditer(block)}


def _event_from_comment(repo: str, number: int, payload: dict[str, Any]) -> ClaimEvent | None:
    if payload.get("action") != "created":
        return None
    comment = payload.get("comment") or {}
    body = str(comment.get("body") or "")
    as_of = _epoch(comment.get("created_at"))
    if as_of is None or not body.strip():
        return None
    stripped = body.lstrip()
    lease = _LEASE_BLOCK_RE.match(stripped)
    if lease:
        fields = _yaml_fields(lease.group("body"))
        if fields.get("agent"):
            return ClaimEvent(repo, number, fields["agent"], fields.get("session", ""), True, as_of)
        return None
    release = _RELEASE_V2_RE.match(stripped)
    if release:
        try:
            fields = json.loads(release.group("body"))
        except json.JSONDecodeError:
            return None
        agent = str(fields.get("agent") or "")
        return ClaimEvent(repo, number, agent, str(fields.get("session") or ""), False, as_of) if agent else None
    legacy = _RELEASE_V1_RE.match(stripped)
    if legacy:
        return ClaimEvent(repo, number, legacy.group("agent"), "", False, as_of)
    return None


def _event_from_pull_request(repo: str, payload: dict[str, Any]) -> list[ClaimEvent]:
    if payload.get("action") not in ("opened", "reopened", "closed"):
        return []
    pr = payload.get("pull_request") or {}
    as_of = _epoch(pr.get("updated_at"))
    if as_of is None:
        return []
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    agent = str((pr.get("user") or {}).get("login") or "")
    held = payload["action"] != "closed"
    events = []
    for raw in dict.fromkeys(_CLOSING_ISSUE_RE.findall(text)):
        try:
            number = require_issue_number(int(raw))
        except ValueError:
            # One bad reference in free text must not discard the rest of the delivery.
            continue
        events.append(ClaimEvent(repo, number, agent, "", held, as_of))
    return events


def parse_claim_event(event_name: str, payload: dict[str, Any], *, org: str = ORG) -> list[ClaimEvent]:
    """Map one verified delivery to zero or more :class:`ClaimEvent` facts. Pure; unknown events give ``[]``."""
    repo = _identity(payload, org)
    if not repo:
        return []
    if event_name == "pull_request":
        return _event_from_pull_request(repo, payload)
    if event_name not in ("issues", "issue_comment"):
        return []
    issue = payload.get("issue") or {}
    try:
        number = require_issue_number(issue.get("number"))
    except ValueError:
        return []
    if event_name == "issue_comment":
        event = _event_from_comment(repo, number, payload)
        return [event] if event else []
    action = payload.get("action")
    as_of = _epoch(issue.get("updated_at"))
    if action not in ("labeled", "unlabeled", "closed") or as_of is None:
        return []
    if action == "closed":
        names = [str((label or {}).get("name") or "") for label in issue.get("labels") or []]
    else:
        names = [str((payload.get("label") or {}).get("name") or "")]
    return [
        ClaimEvent(repo, number, name.removeprefix(CLAIM_PREFIX), "", action == "labeled", as_of)
        for name in names
        if name.startswith(CLAIM_PREFIX)
    ]


def _default_db_path() -> Path:
    override = os.environ.get("CLAIMS_MIRROR_DB")
    if override:
        return Path(override).expanduser()
    base = Path(os.environ.get("RUNNER_DASHBOARD_CONFIG_DIR", str(Path("~/.config/runner-dashboard").expanduser())))
    return base / "claims_mirror.sqlite3"


class ClaimsMirrorStore:
    """SQLite mirror rows plus reconcile bookkeeping; the row PK is ``repo#issue``."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=30.0)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS claim_mirror ("
            "  repo TEXT NOT NULL, issue INTEGER NOT NULL, agent TEXT NOT NULL,"
            "  session TEXT NOT NULL, held INTEGER NOT NULL, source TEXT NOT NULL,"
            "  version INTEGER NOT NULL, as_of REAL NOT NULL, updated_at REAL NOT NULL,"
            "  PRIMARY KEY (repo, issue))"
        )
        self._db.execute("CREATE TABLE IF NOT EXISTS mirror_state (key TEXT PRIMARY KEY, value REAL, text TEXT)")

    def close(self) -> None:
        self._db.close()

    def get(self, repo: str, issue: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM claim_mirror WHERE repo = ? AND issue = ?",
                (repo.casefold(), require_issue_number(issue)),
            ).fetchone()
        return None if row is None else self._row_dict(row)

    @staticmethod
    def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "repo": str(row["repo"]),
            "issue": int(row["issue"]),
            "agent": str(row["agent"]),
            "session": str(row["session"]),
            "held": bool(row["held"]),
            "source": str(row["source"]),
            "version": int(row["version"]),
            "as_of": float(row["as_of"]),
            "updated_at": float(row["updated_at"]),
        }

    def apply(self, event: ClaimEvent, source: str, *, now: float | None = None) -> str:
        """Write ``event`` unless a strictly newer fact is already stored. See module docstring."""
        applied_at = time.time() if now is None else float(now)
        with self._lock:
            row = self._db.execute(
                "SELECT agent, session, held, version, as_of FROM claim_mirror WHERE repo = ? AND issue = ?",
                (event.repo.casefold(), event.issue),
            ).fetchone()
            if row is not None and is_stale_event(event.as_of, float(row["as_of"])):
                return "stale"
            session = event.session
            version = 1
            if row is not None:
                if event.agent == str(row["agent"]) and not session:
                    session = str(row["session"])
                if (
                    event.agent == str(row["agent"])
                    and session == str(row["session"])
                    and int(event.held) == int(row["held"])
                    and event.as_of == float(row["as_of"])
                ):
                    return "unchanged"
                version = int(row["version"]) + 1
            self._db.execute(
                "INSERT INTO claim_mirror (repo, issue, agent, session, held, source, version, as_of, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(repo, issue) DO UPDATE SET agent = excluded.agent, session = excluded.session,"
                "   held = excluded.held, source = excluded.source, version = excluded.version,"
                "   as_of = excluded.as_of, updated_at = excluded.updated_at",
                (
                    event.repo.casefold(),
                    event.issue,
                    event.agent,
                    session,
                    int(event.held),
                    source,
                    version,
                    event.as_of,
                    applied_at,
                ),
            )
        return "applied"

    def note_delivery(self, now: float | None = None) -> None:
        self._set_state("last_delivery", time.time() if now is None else float(now), None)

    def cursor(self) -> float | None:
        return self._state_value("cursor")

    def record_reconcile_ok(self, cursor: float | None, now: float) -> None:
        if cursor is not None:
            self._set_state("cursor", float(cursor), None)
        self._set_state("last_reconcile_ok", float(now), None)
        self._set_state("failures", 0.0, None)
        self._set_state("last_error", None, "")

    def record_reconcile_failure(self, now: float, error: BaseException) -> None:
        failures = (self._state_value("failures") or 0.0) + 1.0
        self._set_state("failures", failures, None)
        self._set_state("last_error", None, f"{type(error).__name__}: {error}"[:300])
        log.warning("claims mirror reconcile failed (%d consecutive): %s", int(failures), error)

    def status(
        self,
        *,
        now: float | None = None,
        lag_budget_s: float | None = None,
        failure_budget: float | None = None,
    ) -> dict[str, Any]:
        """Freshness/alert view (AC-3): lag and failure bounds are stated, never inferred."""
        at = time.time() if now is None else float(now)
        lag_budget = _env_float(LAG_BUDGET_ENV, DEFAULT_LAG_BUDGET_S) if lag_budget_s is None else float(lag_budget_s)
        failure_budget_v = (
            _env_float(FAILURE_BUDGET_ENV, float(DEFAULT_FAILURE_BUDGET))
            if failure_budget is None
            else float(failure_budget)
        )
        delivery = self._state_value("last_delivery")
        reconcile = self._state_value("last_reconcile_ok")
        seen = [value for value in (delivery, reconcile) if value is not None]
        failures = self._state_value("failures") or 0.0
        alerts: list[str] = []
        if not seen or at - max(seen) > lag_budget:
            alerts.append("webhook_lag")
        if failures >= failure_budget_v and failure_budget_v > 0:
            alerts.append("reconcile_failing")
        return {
            "ok": not alerts,
            "alerts": alerts,
            "webhook_lag_s": None if not seen else round(at - max(seen), 3),
            "consecutive_failures": int(failures),
            "cursor": self.cursor(),
            "last_delivery_at": delivery,
            "last_reconcile_ok_at": reconcile,
            "lag_budget_s": lag_budget,
            "failure_budget": failure_budget_v,
            "last_error": self._state_text("last_error"),
        }

    def _set_state(self, key: str, value: float | None, text: str | None) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO mirror_state (key, value, text) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value, text = excluded.text",
                (key, value, text),
            )

    def _state_value(self, key: str) -> float | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM mirror_state WHERE key = ?", (key,)).fetchone()
        return None if row is None or row["value"] is None else float(row["value"])

    def _state_text(self, key: str) -> str:
        with self._lock:
            row = self._db.execute("SELECT text FROM mirror_state WHERE key = ?", (key,)).fetchone()
        return str(row["text"] or "") if row is not None else ""


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def reconcile_repos() -> list[str]:
    """Repos the periodic pass reads (env ``CLAIMS_MIRROR_REPOS``, default Runner_Dashboard)."""
    raw = os.environ.get(RECONCILE_REPOS_ENV, "Runner_Dashboard")
    return [name.strip() for name in raw.split(",") if name.strip()]


Fetch = Callable[[str], Any]


def reconcile_once(
    store: ClaimsMirrorStore,
    fetch: Fetch,
    *,
    now: float | None = None,
    org: str = ORG,
    repos: Sequence[str] | None = None,
    overlap_s: float = RECONCILE_OVERLAP_S,
) -> dict[str, Any]:
    """Re-read GitHub issues updated since the cursor and re-apply their claim facts.

    Pre: ``fetch(endpoint)`` is a synchronous GitHub REST reader (the background
    loop passes ``gh_cli.gh_api_json``); it raises on transport failure.
    Post (success): every readable row carries ``source=reconcile`` and the
    cursor equals the newest ``updated_at`` seen. Post (failure): the cursor is
    untouched and the failure is counted, so the next pass re-reads the window.
    """
    at = time.time() if now is None else float(now)
    scan = list(repos) if repos is not None else reconcile_repos()
    cursor = store.cursor()
    lookback = _env_float(INITIAL_LOOKBACK_ENV, DEFAULT_INITIAL_LOOKBACK_S)
    since = (cursor if cursor is not None else at - lookback) - overlap_s
    since_iso = datetime.fromtimestamp(max(0.0, since), UTC).isoformat()
    applied = 0
    newest: float | None = None
    try:
        for repo in scan:
            endpoint = f"/repos/{org}/{repo}/issues?state=all&sort=updated&per_page=100&since={quote(since_iso)}"
            page = fetch(endpoint)
            if not isinstance(page, list):
                raise RuntimeError(f"reconcile: unexpected issues page shape for {repo}")
            for item in page:
                # Skipping a bad key could advance the retry window past a missed claim.
                number = require_issue_number(item.get("number") if isinstance(item, dict) else None)
                as_of = _epoch(item.get("updated_at"))
                if as_of is None:
                    continue
                newest = as_of if newest is None else max(newest, as_of)
                agent = next(
                    (
                        str((label or {}).get("name") or "").removeprefix(CLAIM_PREFIX)
                        for label in item.get("labels") or []
                        if str((label or {}).get("name") or "").startswith(CLAIM_PREFIX)
                    ),
                    "",
                )
                held = bool(agent) and str(item.get("state") or "").lower() == "open"
                claim = ClaimEvent(repo, number, agent, "", held, as_of)
                if store.apply(claim, SOURCE_RECONCILE, now=at) == "applied":
                    applied += 1
        store.record_reconcile_ok(newest if newest is not None else cursor, at)
    except Exception as exc:
        store.record_reconcile_failure(at, exc)
        raise
    return {"repos": scan, "applied": applied, "cursor": newest if newest is not None else cursor}


_store: ClaimsMirrorStore | None = None
_store_lock = threading.Lock()


def get_store() -> ClaimsMirrorStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = ClaimsMirrorStore(_default_db_path())
        return _store


def reset_mirror_store() -> None:
    """Close and forget the mirror singleton (tests)."""
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
        _store = None
