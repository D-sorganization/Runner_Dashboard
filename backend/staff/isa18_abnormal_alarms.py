"""ISA-18.2 abnormal-condition alarms for the 1-week UpstreamDrift pilot (#4857).

Panel ``th_9b7c1f410c8d``. Tier-1 wakes Barb for read-only diagnosis. Tier-2 notifies
the operator. Nothing here merges, requeues, or releases a hold.

The merge shepherd runs as an Actions job on the bulk pool, so it must not evaluate
alarms in its own process: its sqlite, push transport and budget state are host-local
and unreachable from Barb and the operator (#4857 exact-head review). The job instead
classifies PR nodes with :func:`pull_from_node` and POSTs the compact sweep facts to the
hub (``POST /api/v1/staff/isa18/sweep``, :mod:`routers.staff_isa18`), which runs the
controller here against the live agent-bus store, the initialized push transport, the
``BudgetGuard`` and one state directory.

The hub invokes :meth:`Isa18AlarmController.evaluate` once per 20-minute shepherd
sweep (``SWEEP_INTERVAL_S``). Two consecutive unhealthy sweeps confirm a tier-1
incident; two consecutive healthy sweeps re-arm it. A budget refusal defers the same
incident to the next sweep instead of swallowing it.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from coordination.merge_shepherd import BOUNCE_LIMIT, count_queue_bounces, is_pr_held

log = logging.getLogger("dashboard.staff.isa18")

SWEEP_INTERVAL_S = 20 * 60
HEARTBEAT_STALE_S = 45 * 60
MAX_WAKES_PER_DAY = 3
_CONFIRM = 2
_REARM = 2
_QUOTA_INHIBIT = 0.80
_QUOTA_RELEASE = 0.60
_LA = ZoneInfo("America/Los_Angeles")
_RD_BARB = "rd-barb"
_FLEET = "fleet"
#: The pilot is one repository for one week (panel ``th_9b7c1f410c8d``); the
#: allow-list widens it without a code change.
_PILOT_ENV = "ISA18_PILOT_REPOS"
_PILOT_DEFAULT = "UpstreamDrift"
_TIER1 = frozenset({"queue_starvation", "stale_changes_requested"})
_DEFER_ONE_WAKE = "one wake per sweep"
_QUEUE_HEALTH = frozenset(
    {"queue_starvation", "stale_changes_requested", "manual_hold", "manual_dequeue", "bounce_limit"}
)
_MANUAL = frozenset({"manual", "manual_dequeue", "manually_removed"})


class IncidentLatch(Protocol):
    def acquire_incident_latch(self, *, incident_id: str, repo: str, alarm_tier: str) -> tuple[str, bool]: ...


@dataclass(frozen=True)
class PullFacts:
    number: int
    eligible_unheld: bool = False
    stale_changes_requested_sole: bool = False
    manual_hold: bool = False
    manual_dequeue: bool = False
    bounce_limit: bool = False


@dataclass(frozen=True)
class SweepFacts:
    repo: str
    queue_depth: int
    pulls: tuple[PullFacts, ...]
    quota_fraction: float | None
    heartbeat_age_s: float | None
    now: datetime


@dataclass(frozen=True)
class WakeEnvelope:
    incident_id: str
    repo: str
    alarm_tier: str
    kind: str
    work_number: int
    body: str
    to: str = _RD_BARB


@dataclass(frozen=True)
class OperatorAlarm:
    incident_id: str
    repo: str
    alarm_tier: str
    kind: str
    detail: str


@dataclass(frozen=True)
class SweepResult:
    wakes: tuple[WakeEnvelope, ...]
    operator: tuple[OperatorAlarm, ...]
    skips: tuple[tuple[str, str], ...]


def _bare(repo: str) -> str:
    return repo.rsplit("/", 1)[-1]


def pilot_repos() -> frozenset[str]:
    """Bare names of the repositories in the pilot (#4857).

    ``ISA18_PILOT_REPOS`` is a comma-separated list of bare or org-qualified
    names. Unset or blank yields the single repository the panel authorised, so
    an env-less hub never alarm-wakes fleet-wide.
    """
    raw = os.environ.get(_PILOT_ENV, "")
    names = frozenset({part.strip().rsplit("/", 1)[-1] for part in raw.split(",") if part.strip()})
    return names or frozenset({_PILOT_DEFAULT})


def in_pilot(repo: str) -> bool:
    """True when ``repo`` (bare or ``owner/name``) is inside :func:`pilot_repos`."""
    return _bare(repo) in pilot_repos()


def _day(now: datetime) -> str:
    return now.astimezone(_LA).date().isoformat()


def _head_commit(node: Mapping[str, Any]) -> Mapping[str, Any]:
    commits = node.get("commits")
    nodes = commits.get("nodes") if isinstance(commits, Mapping) else None
    if not isinstance(nodes, list) or not nodes or not isinstance(nodes[-1], Mapping):
        return {}
    commit = nodes[-1].get("commit")
    return commit if isinstance(commit, Mapping) else {}


def _checks(node: Mapping[str, Any]) -> str:
    rollup = _head_commit(node).get("statusCheckRollup")
    state = rollup.get("state") if isinstance(rollup, Mapping) else None
    return str(state or "UNKNOWN").upper()


def _head_at(node: Mapping[str, Any]) -> str:
    return str(_head_commit(node).get("committedDate") or "")


def _parse_utc_timestamp(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or ``None``.

    Pre: ``value`` is a string.
    Post: returns a timezone-aware UTC ``datetime`` or ``None`` when empty,
    unparseable, or naive (no offset).
    """
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _manual_dequeue(node: Mapping[str, Any]) -> bool:
    head_dt = _parse_utc_timestamp(_head_at(node))
    for event in (node.get("timelineItems") or {}).get("nodes") or []:
        if not isinstance(event, Mapping):
            continue
        if str(event.get("reason") or "").casefold() not in _MANUAL:
            continue
        if head_dt is None:
            return True
        created_dt = _parse_utc_timestamp(str(event.get("createdAt") or ""))
        if created_dt is not None and created_dt > head_dt:
            return True
    return False


def _sole_stale(node: Mapping[str, Any], *, held: bool, checks: str, queued: bool) -> bool:
    """True when a prior-head changes_requested review is the only apparent blocker."""
    if held or queued or bool(node.get("isDraft")) or str(node.get("mergeable") or "").upper() == "CONFLICTING":
        return False
    if checks != "SUCCESS" or str(node.get("reviewDecision") or "").upper() != "CHANGES_REQUESTED":
        return False
    head = str(node.get("headRefOid") or "")
    oids: list[str] = []
    for rev in (node.get("reviews") or {}).get("nodes") or []:
        if not isinstance(rev, Mapping) or str(rev.get("state") or "").upper() != "CHANGES_REQUESTED":
            continue
        commit = rev.get("commit") if isinstance(rev.get("commit"), Mapping) else {}
        oids.append(str((commit or {}).get("oid") or ""))
    return bool(head and oids and all(oid != head for oid in oids))


def pull_from_node(node: Mapping[str, Any]) -> PullFacts:
    number = int(node.get("number") or 0)
    if number <= 0:
        raise ValueError("pull number must be positive")
    labels = [
        str(item.get("name") or "")
        for item in ((node.get("labels") or {}).get("nodes") or [])
        if isinstance(item, Mapping)
    ]
    held = is_pr_held(labels, str(node.get("title") or ""))
    entry = node.get("mergeQueueEntry")
    queued = isinstance(entry, Mapping) and entry.get("position") is not None
    checks = _checks(node)
    stale = _sole_stale(node, held=held, checks=checks, queued=queued)
    manual = _manual_dequeue(node)
    bounced = count_queue_bounces(node) >= BOUNCE_LIMIT
    open_pr = str(node.get("state") or "OPEN").upper() == "OPEN"
    eligible = (
        open_pr
        and not bool(node.get("isDraft"))
        and not held
        and not queued
        and checks == "SUCCESS"
        and str(node.get("mergeable") or "").upper() == "MERGEABLE"
        and not stale
        and not manual
        and not bounced
    )
    return PullFacts(number, eligible, stale, held, manual, bounced)


def facts_from_nodes(
    repo: str,
    queue_depth: int,
    nodes: Sequence[Mapping[str, Any]],
    *,
    quota_fraction: float | None,
    heartbeat_age_s: float | None,
    now: datetime,
) -> SweepFacts:
    """Build one sweep from shepherd GraphQL nodes. Pre: ``queue_depth >= 0``."""
    if queue_depth < 0:
        raise ValueError("queue_depth must be >= 0")
    pulls = tuple(pull_from_node(node) for node in nodes if isinstance(node, Mapping))
    return SweepFacts(repo, queue_depth, pulls, quota_fraction, heartbeat_age_s, now)


class Isa18AlarmController:
    """Latch-before-budget evaluator. Mutable skip notes stay out of the latch payload."""

    def __init__(
        self,
        latch: IncidentLatch,
        *,
        state_path: Path,
        can_run: Callable[[], tuple[bool, str]],
        publish_wake: Callable[[WakeEnvelope], None],
        notify_operator: Callable[[str, str, str], None],
    ) -> None:
        self._latch = latch
        self._path = state_path
        self._can_run = can_run
        self._publish = publish_wake
        self._notify = notify_operator
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def evaluate(self, facts: SweepFacts) -> SweepResult:
        """One 20-minute sweep. Post: at most one tier-1 wake; tier-2 never publishes."""
        self._check(facts)
        inhibited = self._update_quota(facts)
        flags = self._flags(facts, inhibited)
        wakes: list[WakeEnvelope] = []
        operator: list[OperatorAlarm] = []
        skips: list[tuple[str, str]] = []
        suppressed = flags["missing_heartbeat"]
        for kind in (
            "queue_starvation",
            "stale_changes_requested",
            "manual_hold",
            "manual_dequeue",
            "bounce_limit",
            "quota_pressure",
            "missing_heartbeat",
        ):
            if suppressed and kind in _QUEUE_HEALTH:
                self._put(self._blank(facts.repo, kind, skip="telemetry suppressed"))
                skips.append((kind, "telemetry suppressed"))
                continue
            if kind in _TIER1:
                wake, skip = self._tier1(facts, kind, flags[kind], inhibited, defer_issue=bool(wakes))
                if wake is not None:
                    wakes.append(wake)
                if skip:
                    skips.append((kind, skip))
            else:
                alarm = self._tier2(facts, kind, flags[kind])
                if alarm is not None:
                    operator.append(alarm)
        result = SweepResult(tuple(wakes), tuple(operator), tuple(skips))
        if len(result.wakes) > 1:
            raise RuntimeError("postcondition: at most one tier-1 wake per sweep")
        if not all(item.alarm_tier == "tier1" and item.to == _RD_BARB and "#" not in item.to for item in result.wakes):
            raise RuntimeError("postcondition: tier-1 wakes address rd-barb only")
        if not all(item.alarm_tier == "tier2" for item in result.operator):
            raise RuntimeError("postcondition: tier-2 alarms never publish to the bus")
        return result

    def observe_facts(
        self,
        repo: str,
        queue_depth: int,
        pulls: tuple[PullFacts, ...],
        *,
        now: datetime,
        quota_fraction: float | None = None,
    ) -> SweepResult:
        """Evaluate pre-classified pull facts (hub ingest, #4857 review).

        Pre: ``pulls`` came from :func:`pull_from_node`. The live quota is read here,
        in the hub process, when the caller does not supply one. A repository sweep
        carries no telemetry measurement: the synthetic ``fleet`` sweep in
        :meth:`observe_heartbeat` owns heartbeat-gap detection, so the queue-health
        suppression applies to sweeps that do carry an age (#4857 review reword).
        """
        if not in_pilot(repo):
            return SweepResult((), (), ((repo, "outside pilot"),))
        facts = SweepFacts(
            repo,
            queue_depth,
            pulls,
            quota_fraction if quota_fraction is not None else _read_quota(now),
            None,
            now,
        )
        return self.evaluate(facts)

    def observe_heartbeat(self, *, now: datetime) -> None:
        """Record the start of a pass and report any preceding gap retrospectively."""
        self.evaluate(SweepFacts(_FLEET, 0, (), None, self._heartbeat_age(now), now))
        self._record_heartbeat(now)

    def _tier1(
        self, facts: SweepFacts, kind: str, active: bool, inhibited: bool, *, defer_issue: bool = False
    ) -> tuple[WakeEnvelope | None, str]:
        row = self._get(facts.repo, kind)
        if not active:
            row["bad"] = 0
            if row["incident"]:
                row["good"] = int(row["good"]) + 1
                if int(row["good"]) >= _REARM:
                    row["incident"] = ""
                    row["good"] = 0
            else:
                row["good"] = 0
            row["skip"] = "healthy"
            self._put(row)
            return None, "healthy"
        row["good"] = 0
        incident = str(row["incident"])
        # Delivery is its own fact, never inferred from the mutable skip note: a cap,
        # inhibit or budget block overwrites ``skip`` but must not coalesce away a
        # latched wake that was never published (#4859 exact-head review).
        if incident and self._meta_get(self._delivered_key(facts.repo, kind)) == incident:
            row["skip"] = "coalesced"
            self._put(row)
            return None, "coalesced"
        if not incident:
            row["bad"] = int(row["bad"]) + 1
            row["skip"] = "pending confirmation"
            self._put(row)
            if int(row["bad"]) < _CONFIRM:
                return None, "pending confirmation"
            blocked = self._blocked_note(facts, inhibited)
            if blocked:
                row["skip"] = blocked
                self._put(row)
                return None, blocked
            incident = self._next_id(facts.repo, kind)
            _outbox_id, created = self._latch.acquire_incident_latch(
                incident_id=incident, repo=_bare(facts.repo), alarm_tier="tier1"
            )
            row["incident"] = incident
            row["skip"] = "latched"
            self._put(row)
            if not created:
                return None, "coalesced"
        else:
            # A prior sweep latched this incident but did not deliver it (budget refusal,
            # cap, inhibit or publish failure): retry it rather than coalescing it away.
            blocked = self._blocked_note(facts, inhibited)
            if blocked:
                row["skip"] = blocked
                self._put(row)
                return None, blocked
        return self._publish_or_defer_tier1(facts, kind, row, incident, defer_issue=defer_issue)

    def _publish_or_defer_tier1(
        self, facts: SweepFacts, kind: str, row: dict[str, Any], incident: str, *, defer_issue: bool
    ) -> tuple[WakeEnvelope | None, str]:
        """Issue one tier-1 wake. A second confirmed condition stays latched for the next sweep.

        Pre: ``incident`` is already stored on ``row``. Post: at most the caller publishes one
        wake per sweep; a deferred incident is not marked delivered.
        """
        if defer_issue:
            return self._defer(row, incident, _DEFER_ONE_WAKE)
        return self._issue_tier1(facts, kind, row, incident)

    def _blocked_note(self, facts: SweepFacts, inhibited: bool) -> str:
        """The cap/inhibit reason that blocks issuing, or ``""`` when unblocked."""
        if self._wakes_on(_day(facts.now)) >= MAX_WAKES_PER_DAY:
            return "daily cap"
        if inhibited:
            return "quota inhibit"
        return ""

    def _issue_tier1(
        self, facts: SweepFacts, kind: str, row: dict[str, Any], incident: str
    ) -> tuple[WakeEnvelope | None, str]:
        """Spend the cap slot only after the wake really publishes; any failure stays retryable.

        Post: on return with an envelope, the cap slot is reserved and the incident is
        marked delivered; otherwise neither happened and the next unhealthy sweep retries
        the same incident id (the bus ``idempotency_key`` makes a re-publish safe).
        """
        ok, reason = self._can_run()
        if not ok:
            return self._defer(row, incident, f"budget:{reason}")
        numbers = self._numbers(kind, facts)
        env = WakeEnvelope(
            incident_id=incident,
            repo=_bare(facts.repo),
            alarm_tier="tier1",
            kind=kind,
            work_number=min(numbers),
            body=(
                f"ISA-18.2 {kind} on {facts.repo} (PRs {', '.join(str(n) for n in numbers)}). "
                "Read-only diagnosis and escalation only. Do not merge, requeue, or release holds."
            ),
        )
        try:
            self._publish(env)
        except Exception as exc:  # noqa: BLE001 - one failed publish must not abort the sweep or drop the incident
            return self._defer(row, incident, f"publish:{type(exc).__name__}")
        self._reserve(_day(facts.now))
        self._meta_set(self._delivered_key(facts.repo, kind), incident)
        row["skip"] = "latched"
        self._put(row)
        return env, ""

    def _defer(self, row: dict[str, Any], incident: str, note: str) -> tuple[None, str]:
        """Keep a latched, undelivered incident retryable under ``note``."""
        row["skip"] = note
        self._put(row)
        log.warning("ISA-18.2 tier-1 wake %s deferred: %s", incident, note)
        return None, note

    @staticmethod
    def _delivered_key(repo: str, kind: str) -> str:
        return f"delivered:{repo}:{kind}"

    def _tier2(self, facts: SweepFacts, kind: str, active: bool) -> OperatorAlarm | None:
        row = self._get(facts.repo, kind)
        if not active:
            if row["incident"]:
                row["incident"] = ""
                row["skip"] = "healthy"
                self._put(row)
            return None
        detail = self._detail(kind, facts)
        if not row["incident"]:
            incident = self._next_id(facts.repo, kind)
            self._latch.acquire_incident_latch(incident_id=incident, repo=_bare(facts.repo), alarm_tier="tier2")
            row["incident"] = incident
            row["skip"] = "operator"
            self._put(row)
            title = f"ISA-18.2 {kind.replace('_', ' ')}"
            self._notify("staff.escalation", title, detail)
        return OperatorAlarm(str(row["incident"]), facts.repo, "tier2", kind, detail)

    def _flags(self, facts: SweepFacts, inhibited: bool) -> dict[str, bool]:
        pulls = facts.pulls
        age = facts.heartbeat_age_s
        return {
            "queue_starvation": facts.queue_depth == 0 and any(pull.eligible_unheld for pull in pulls),
            "stale_changes_requested": any(pull.stale_changes_requested_sole for pull in pulls),
            "manual_hold": any(pull.manual_hold for pull in pulls),
            "manual_dequeue": any(pull.manual_dequeue for pull in pulls),
            "bounce_limit": any(pull.bounce_limit for pull in pulls),
            "quota_pressure": inhibited,
            "missing_heartbeat": age is not None and age > HEARTBEAT_STALE_S,
        }

    def _numbers(self, kind: str, facts: SweepFacts) -> tuple[int, ...]:
        if kind == "queue_starvation":
            nums = tuple(pull.number for pull in facts.pulls if pull.eligible_unheld)
        elif kind == "stale_changes_requested":
            nums = tuple(pull.number for pull in facts.pulls if pull.stale_changes_requested_sole)
        elif kind == "manual_hold":
            nums = tuple(pull.number for pull in facts.pulls if pull.manual_hold)
        elif kind == "manual_dequeue":
            nums = tuple(pull.number for pull in facts.pulls if pull.manual_dequeue)
        else:
            nums = tuple(pull.number for pull in facts.pulls if pull.bounce_limit)
        if not nums:
            raise ValueError(f"{kind} has no pull numbers")
        return nums

    def _detail(self, kind: str, facts: SweepFacts) -> str:
        if kind == "missing_heartbeat":
            return f"{facts.repo}: shepherd heartbeat missing"
        if kind == "quota_pressure":
            return f"{facts.repo}: quota pressure {facts.quota_fraction}"
        return f"{facts.repo}: PRs {', '.join(str(n) for n in self._numbers(kind, facts))}"

    def _check(self, facts: SweepFacts) -> None:
        if not facts.repo or facts.queue_depth < 0:
            raise ValueError("repo and a non-negative queue_depth are required")
        if facts.now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        if facts.quota_fraction is not None and not 0 <= facts.quota_fraction <= 1:
            raise ValueError("quota_fraction must be between 0 and 1")
        if facts.heartbeat_age_s is not None and facts.heartbeat_age_s < 0:
            raise ValueError("heartbeat_age_s must be >= 0")
        if any(pull.number <= 0 for pull in facts.pulls):
            raise ValueError("pull numbers must be positive")

    def _update_quota(self, facts: SweepFacts) -> bool:
        key = f"quota:{facts.repo}"
        inhibited = self._meta_get(key) == "1"
        fraction = facts.quota_fraction
        if fraction is None:
            return inhibited
        if fraction >= _QUOTA_INHIBIT:
            inhibited = True
        elif fraction < _QUOTA_RELEASE:
            inhibited = False
        self._meta_set(key, "1" if inhibited else "0")
        return inhibited

    def _wakes_on(self, day: str) -> int:
        return int(self._meta_get(f"wakes:{day}") or "0")

    def _reserve(self, day: str) -> None:
        self._meta_set(f"wakes:{day}", str(self._wakes_on(day) + 1))

    def _next_id(self, repo: str, kind: str) -> str:
        seq = int(self._meta_get("seq") or "0") + 1
        self._meta_set("seq", str(seq))
        return f"isa18-{kind}-{_bare(repo)}-{seq}"

    def _heartbeat_age(self, now: datetime) -> float | None:
        raw = self._meta_get("heartbeat")
        if not raw:
            return None
        stored = _parse_utc_timestamp(raw)
        if stored is None:
            return None
        age = (now.astimezone(UTC) - stored).total_seconds()
        return 0.0 if age < 0 else age

    def _record_heartbeat(self, now: datetime) -> None:
        """Persist the resumed heartbeat and re-arm its incident together.

        Post: the stored stamp is ``max(existing, now)``. A replayed or clock-skewed
        earlier observation does not move it backward.
        """
        with self._conn() as conn:
            row = conn.execute("SELECT v FROM meta WHERE k = 'heartbeat'").fetchone()
            stamp = now
            if row is not None:
                stored = _parse_utc_timestamp(str(row["v"]))
                if stored is not None and now.astimezone(UTC) <= stored:
                    stamp = stored
            conn.execute(
                "INSERT INTO meta (k, v) VALUES ('heartbeat', ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (stamp.isoformat(),),
            )
            conn.execute(
                "UPDATE cond SET incident = '', skip = 'healthy' "
                "WHERE repo = ? AND kind = 'missing_heartbeat' AND incident <> ''",
                (_FLEET,),
            )

    def _blank(self, repo: str, kind: str, *, skip: str) -> dict[str, Any]:
        return {"repo": repo, "kind": kind, "bad": 0, "good": 0, "incident": "", "skip": skip}

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cond (repo TEXT NOT NULL, kind TEXT NOT NULL, bad INTEGER NOT NULL, "
            "good INTEGER NOT NULL, incident TEXT NOT NULL, skip TEXT NOT NULL, PRIMARY KEY (repo, kind))"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        return conn

    def _get(self, repo: str, kind: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM cond WHERE repo = ? AND kind = ?", (repo, kind)).fetchone()
        if row is None:
            return self._blank(repo, kind, skip="")
        return dict(row)

    def _put(self, row: Mapping[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO cond (repo, kind, bad, good, incident, skip) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(repo, kind) DO UPDATE SET bad = excluded.bad, good = excluded.good, "
                "incident = excluded.incident, skip = excluded.skip",
                (row["repo"], row["kind"], row["bad"], row["good"], row["incident"], row["skip"]),
            )

    def _meta_get(self, key: str) -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return "" if row is None else str(row["v"])

    def _meta_set(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, value),
            )


class AgentBusWakePublisher:
    """One-shot tier-1 publish to role principal ``rd-barb``. A replay does not post again."""

    SESSION = "isa18-sweep"

    def __init__(self, store: Any) -> None:
        self._store = store

    def publish(self, env: WakeEnvelope) -> None:
        if env.to != _RD_BARB or "#" in env.to or env.alarm_tier != "tier1" or env.work_number <= 0:
            raise ValueError("tier-1 wakes address rd-barb with alarm_tier tier1 and a pull number")
        self._ensure()
        from agent_bus.models import SendBody

        self._store.send(
            SendBody(
                session=self.SESSION,
                to=env.to,
                type="request",
                repo=env.repo,
                work_kind="pr",
                work_number=env.work_number,
                body=env.body,
                idempotency_key=env.incident_id,
                alarm_tier="tier1",
            )
        )

    def _ensure(self) -> None:
        from identity import Principal

        row = self._store.get_principal(self.SESSION)
        if row is not None and row.live():
            return
        self._store.register(
            session_id=self.SESSION,
            role="isa18-sweep",
            provider="runner-dashboard",
            node="hub",
            principal=Principal(id="agent-isa18-sweep", type="bot", name="isa18", roles=["bot"]),
            lease_seconds=3600,
            mint_token=False,
        )


def _read_quota(now: datetime) -> float | None:
    try:
        from staff.quota import for_provider
    except Exception:
        return None
    peaks: list[float] = []
    for provider in ("claude", "codex"):
        try:
            snap = for_provider(provider, now)
        except Exception:
            continue
        peak = snap.peak() if snap is not None else None
        if peak is not None:
            # A provider snapshot reporting >100% must not fail ``_check`` and
            # drop the whole sweep for this repo.
            peaks.append(min(1.0, max(0.0, float(peak.used_percent) / 100.0)))
    return max(peaks) if peaks else None


def _default_can_run() -> tuple[bool, str]:
    try:
        from staff.budget import BudgetGuard
        from staff.runner import get_runner

        runner = get_runner()
        role = runner.roles().get("rd-barb") or runner.roles().get("barb")
        if role is None:
            return False, "rd-barb role missing"
        return BudgetGuard(runner.store).can_run(role)
    except Exception as exc:
        log.warning("isa18 budget check unavailable: %s", exc)
        return False, "budget unavailable"


def state_dir() -> Path:
    """Persistent pilot directory. Survives a fresh shepherd checkout on the same host."""
    override = os.environ.get("ISA18_STATE_DIR", "")
    path = Path(override).expanduser() if override else Path.home() / ".config" / "runner-dashboard" / "isa18"
    path.mkdir(parents=True, exist_ok=True)
    return path


_CONTROLLERS: dict[str, Isa18AlarmController] = {}


def default_controller() -> Isa18AlarmController:
    """Process-wide controller for the hub process. Sweep tests inject their own.

    Delivery must reach the hub's live seams: the agent-bus singleton (same sqlite the
    inbox APIs and the OpenBot drainer read), the conversation store's live outbox, and
    ``push.notify`` over the transport ``server.py`` initialized (#4857 exact-head review).
    """
    key = str(state_dir())
    existing = _CONTROLLERS.get(key)
    if existing is not None:
        return existing
    import push
    from staff.conversations import get_conversation_store

    root = state_dir()
    conversations = get_conversation_store()
    bus_holder: dict[str, AgentBusWakePublisher] = {}

    def publish(env: WakeEnvelope) -> None:
        if "publisher" not in bus_holder:
            from agent_bus.store import get_store

            bus_holder["publisher"] = AgentBusWakePublisher(get_store())
        bus_holder["publisher"].publish(env)

    ctrl = Isa18AlarmController(
        conversations.barb_outbox(),
        state_path=root / "state.sqlite3",
        can_run=_default_can_run,
        publish_wake=publish,
        notify_operator=push.notify,
    )
    _CONTROLLERS[key] = ctrl
    return ctrl
