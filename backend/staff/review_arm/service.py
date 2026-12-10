"""One bounded pr-remediator cycle with injected hub capabilities.

No provider or GitHub credentials live here. Deployment wiring must supply the
existing dispatch policy (including rate/capacity admission) and the arm-only
capability; dry-run never calls either capability.

A cycle first processes finished review runs (verdict phase, see
``processor.py``), then runs intake (review dispatch / arm / escalate). The
service publishes a status snapshot with the last intake, dispatch, verdict
and arm times, the per-repo last complete scan and the escalation ratio, and
raises one stall alert per episode when work is indicated (queue non-empty, a
failing source or an escalation storm) but nothing was dispatched or armed for
``stall_minutes``.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter, deque
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from staff.review_arm.intake import Backoff
from staff.review_arm.playbook import PlaybookConfig
from staff.review_arm.playbook_shadow import ShadowComparison, summarize_shadow
from staff.review_arm.policy import HELD_PRS, Candidate, Decision, ReviewArmPolicy
from staff.review_arm.processor import VerdictProcessor
from staff.review_arm.sequential_stop import PlaybookAutoRevertEvent, SequentialStopEvaluator

log = logging.getLogger(__name__)

RECENT_DECISIONS = 50
#: #4773 storm rule: >= this share of evaluated decisions escalated across >= this many distinct CLEAN heads.
STORM_ESCALATION_RATIO = 0.3
STORM_CLEAN_HEADS = 10
_OUTCOME_WINDOW_MAX = 4000


class HubPort(Protocol):
    def candidates(self) -> Iterable[Candidate]: ...
    def repos(self) -> tuple[str, ...]: ...  # optional (#4773): full scan list, even when empty

    def refresh(self, candidate: Candidate) -> Candidate: ...
    def dispatch(self, candidate: Candidate, decision: Decision) -> None: ...
    def arm(self, candidate: Candidate) -> None: ...
    def escalate(self, candidate: Candidate, reason: str) -> None: ...


Alert = Callable[[str, str], None]
#: Observation-only playbook comparison; ``None`` means the evidence was unavailable.
Shadow = Callable[[Candidate, Decision], ShadowComparison | None]


def _iso(ts: datetime | None) -> str:
    return ts.isoformat() if ts else ""


def _is_clean_unarmed(c: Candidate) -> bool:
    """CLEAN merge state with nothing armed and nothing queued (#4773 pending-work gauge)."""
    return c.merge_state == "CLEAN" and not c.armed and not c.in_merge_queue


class ReviewArmService:
    """Single-flight loop; all state published as detached read-only snapshots."""

    def __init__(
        self,
        port: HubPort,
        *,
        enabled: bool = False,
        dry_run: bool = True,
        held_prs: frozenset[tuple[str, int]] = HELD_PRS,
        processor: VerdictProcessor | None = None,
        max_dispatch: int = 12,
        stall_minutes: int = 60,
        alert: Alert | None = None,
        host: str = "",
        shadow: Shadow | None = None,
        playbook: PlaybookConfig | None = None,
        sequential_evaluator: SequentialStopEvaluator | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if max_dispatch < 0 or stall_minutes < 1:
            raise ValueError("max_dispatch must be >= 0 and stall_minutes >= 1")
        self._port = port
        self.enabled = enabled
        self.dry_run = dry_run
        self.host = host
        self._held_prs = held_prs
        self._processor = processor
        self._max_dispatch = max_dispatch
        self._stall = timedelta(minutes=stall_minutes)
        self._alert = alert
        self._shadow = shadow
        self._playbook = playbook
        self._sequential = sequential_evaluator
        self._policy = ReviewArmPolicy(playbook, held_prs)
        self._clock = clock
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._started = clock()
        self._last_cycle = ""
        self._counts: dict[str, int] = {}
        self._escalations: list[dict[str, str | int]] = []
        self._times: dict[str, datetime | None] = {"intake": None, "dispatch": None, "verdict": None, "arm": None}
        self._queue_depth = 0
        self._recent: deque[dict[str, Any]] = deque(maxlen=RECENT_DECISIONS)
        self._stalled_since: datetime | None = None
        self._last_complete_scan: dict[str, datetime] = {}
        self._outcomes: deque[tuple[datetime, str, bool, bool]] = deque(maxlen=_OUTCOME_WINDOW_MAX)

    def status(self) -> dict[str, object]:
        now = self._clock()
        with self._state_lock:
            return {
                "role": "pr-remediator",
                "enabled": self.enabled,
                "dry_run": self.dry_run,
                "host": self.host,
                "last_cycle": self._last_cycle,
                "last_intake": _iso(self._times["intake"]),
                "last_dispatch": _iso(self._times["dispatch"]),
                "last_verdict": _iso(self._times["verdict"]),
                "last_arm": _iso(self._times["arm"]),
                "queue_depth": self._queue_depth,
                "stalled_since": _iso(self._stalled_since),
                "last_complete_scan": {repo: _iso(ts) for repo, ts in sorted(self._last_complete_scan.items())},
                "escalation_ratio": self._window_stats(now)[0],
                "counts": dict(self._counts),
                # Observation only (#4888): agreement evidence over the bounded
                # decision journal; the playbook stays enabled: false.
                "shadow_evidence": summarize_shadow(self._recent).as_dict(),
                "playbook_state": self._playbook_state(),
                "auto_revert_event": self._auto_revert_event(),
                "escalations": [dict(e) for e in self._escalations],
                "recent_decisions": [dict(d) for d in self._recent],
            }

    def _note(self, kind: str, **fields: Any) -> None:
        now = self._clock()
        with self._state_lock:
            if kind in self._times:
                self._times[kind] = now
            if fields:
                self._recent.append({"at": now.isoformat(), "event": kind, **fields})

    def _decide(self, c: Candidate) -> Decision:
        """Risk-tiered decision when configured; the shipped playbook stays legacy."""
        return self._policy.decide(c, self._playbook, self._sequential)

    def _playbook_state(self) -> dict[str, object]:
        cfg = self._playbook
        sequential = self._sequential
        state: dict[str, object] = {
            "configured": cfg is not None,
            "enabled": bool(cfg and cfg.enabled),
            "auto_reverted": bool(sequential and sequential.auto_reverted),
        }
        if cfg is not None:
            from staff.review_arm.playbook import validate_playbook_activation  # noqa: PLC0415

            try:
                validate_playbook_activation(cfg)
                state["activation"] = "active" if cfg.enabled else "on_hold"
            except ValueError as exc:
                state["activation"] = f"blocked:{exc}"
        if sequential is not None:
            state.update(sequential.state())
        return state

    def _auto_revert_event(self) -> PlaybookAutoRevertEvent | None:
        if self._sequential is None or not self._sequential.auto_reverted:
            return None
        return self._sequential.state().get("event")  # type: ignore[return-value]

    def record_outcome(
        self,
        *,
        escaped_defect: bool,
        observed_at: datetime | None = None,
        pr: str = "",
    ) -> PlaybookAutoRevertEvent | None:
        """Feed one post-merge outcome to the Bayesian stop rule and surface any revert."""
        if self._sequential is None:
            return None
        at = observed_at or self._clock()
        self._sequential.record_outcome(escaped_defect=escaped_defect, observed_at=at, pr=pr)
        event = self._sequential.update_and_check(at)
        if event is not None:
            log.warning("review playbook auto-reverted after %s samples: %s", event.samples, event.reason)
            if self._alert is not None:
                try:
                    self._alert("review playbook auto-reverted", event.reason)
                except Exception:  # noqa: BLE001 - an alert failure must not undo the revert
                    log.exception("review playbook auto-revert alert failed")
        return event

    def cycle(self) -> None:
        """Disabled means no reads; errors fail closed and are visible by reason."""
        if not self.enabled or not self._lock.acquire(blocking=False):
            return
        counts: Counter[str] = Counter()
        escalations: list[dict[str, str | int]] = []
        try:
            self._verdict_phase(counts)
            deferred = self._intake_phase(counts, escalations)
            pending = len(self._processor.pending()) if self._processor else 0
            with self._state_lock:
                self._queue_depth = deferred + pending
        except Exception:  # noqa: BLE001 — failures must never trigger a mutation.
            counts["source_error"] += 1
            log.exception("review-arm source unavailable; cycle stopped")
        finally:
            with self._state_lock:
                self._last_cycle = self._clock().isoformat()
                self._counts = dict(counts)
                self._escalations = escalations[-100:]
            self._lock.release()
        self.check_stall()

    def _verdict_phase(self, counts: Counter[str]) -> None:
        if self._processor is None:
            return
        for dispatch in self._processor.pending():
            try:
                result = self._processor.process(dispatch)
            except Backoff:
                raise
            except Exception:  # noqa: BLE001 — one bad run never blocks the others
                counts["verdict_error"] += 1
                log.exception("review-arm verdict processing failed for %s", dispatch.get("run_id"))
                continue
            if result is None:
                continue
            counts[f"verdict_{result.decision.action}"] += 1
            fields = {
                "repo": result.repo,
                "pr": result.pr,
                "head": result.head[:8],
                "run": result.run_id,
                "verdict": result.verdict,
                "action": result.decision.action,
                "reason": result.decision.reason,
            }
            self._note("verdict", **fields)
            if result.armed or (self.dry_run and result.decision.action == "arm"):
                self._note("arm")

    def _intake_phase(self, counts: Counter[str], escalations: list[dict[str, str | int]]) -> int:
        """Returns how many review obligations were deferred (queue depth).

        Candidates arrive grouped by repository (Intake contract): a repo boundary
        proves the previous snapshot was fully consumed; a raised scan leaves its
        repo unmarked (fail closed, #4773).
        """
        budget = {"dispatch": self._max_dispatch, "deferred": 0}
        last_repo: str | None = None
        for candidate in self._port.candidates():
            if last_repo is not None and candidate.repo != last_repo:
                self._scan_completed(last_repo)
            last_repo = candidate.repo
            self._process(candidate, counts, escalations, budget)
        if last_repo is not None:
            self._scan_completed(last_repo)
        for repo in self._declared_repos():
            self._scan_completed(repo)  # empty or skipped repos still completed a scan
        self._note("intake")
        return budget["deferred"]

    def _declared_repos(self) -> tuple[str, ...]:
        try:
            repos = tuple(self._port.repos())
        except Exception:  # noqa: BLE001 — optional port capability
            return ()
        return repos if all(isinstance(r, str) and r for r in repos) else ()

    def _scan_completed(self, repo: str) -> None:
        with self._state_lock:
            self._last_complete_scan[repo] = self._clock()

    def _process(
        self,
        c: Candidate,
        counts: Counter[str],
        escalations: list[dict[str, str | int]],
        budget: dict[str, int],
    ) -> None:
        decision: Decision | None = None
        try:
            decision = self._decide(c)
            # Counted ahead of every early return: a cap-deferred or head-moved PR is still
            # CLEAN work the loop has not armed, so the gauge must not track the decision path.
            if _is_clean_unarmed(c):
                counts["clean_unarmed"] += 1
            if decision.action == "review" and budget["dispatch"] <= 0:
                counts["dispatch_cap_defer"] += 1
                budget["deferred"] += 1
                return
            if decision.action in {"arm", "review"} and not self.dry_run:
                fresh = self._port.refresh(c)
                if (fresh.repo, fresh.pr, fresh.head_sha) != (c.repo, c.pr, c.head_sha):
                    counts["head_moved"] += 1
                    return
                c = fresh
                decision = self._decide(c)
            key = decision.reason if decision.action == "skip" else decision.action
            counts[key] += 1
            self._record_outcome(c, decision)
            log.info(
                "review-arm %s#%s @%s: %s (%s) dry_run=%s",
                c.repo,
                c.pr,
                c.head_sha,
                decision.action,
                decision.reason,
                self.dry_run,
            )
            if decision.action != "skip":
                self._note(
                    "decision",
                    repo=c.repo,
                    pr=c.pr,
                    head=c.head_sha[:8],
                    action=decision.action,
                    reason=decision.reason,
                    provider=decision.provider,
                )
            if decision.action == "escalate":
                escalations.append({"repo": c.repo, "pr": c.pr, "head_sha": c.head_sha, "reason": decision.reason})
            if decision.action == "review":
                budget["dispatch"] -= 1
            self._record_shadow(c, decision, counts)
            if self.dry_run:
                if decision.action in {"review", "arm"}:
                    self._note("dispatch" if decision.action == "review" else "arm")
                if decision.action == "review":
                    budget["deferred"] += 1  # the obligation stays open: nothing was dispatched
                return
            if decision.action == "review":
                self._port.dispatch(c, decision)
                self._note("dispatch")
            elif decision.action == "arm":
                self._port.arm(c)
                self._note("arm")
            elif decision.action == "escalate":
                self._port.escalate(c, decision.reason)
        except Backoff:
            raise
        except Exception:  # noqa: BLE001 — admission and arm refusals are terminal for this PR/cycle.
            counts["action_error"] += 1
            if decision is not None and decision.action == "review":
                budget["deferred"] += 1
            log.exception("review-arm refused %s#%s", c.repo, c.pr)

    def _record_shadow(self, c: Candidate, decision: Decision, counts: Counter[str]) -> None:
        """Journal the playbook's view of an arm decision; never changes the decision.

        Observation only (#4888 slice 3): the playbook stays ``enabled: false``, and the
        comparison accrues agreement evidence for the RD#4887/#4897 gate. Only ``arm``
        outcomes are compared — they are the gate result the playbook can ratify or
        refuse, and bounding to them keeps the extra reads rare. Any failure, including
        ``Backoff``, is counted and never raised, so the arm path is untouched.
        """
        if self._shadow is None or decision.action != "arm":
            return
        try:
            comparison = self._shadow(c, decision)
        except Exception:  # noqa: BLE001 — observation must never break the arm path
            counts["shadow_error"] += 1
            log.exception("review-arm: playbook shadow failed on %s#%s", c.repo, c.pr)
            return
        if comparison is None:
            counts["shadow_unavailable"] += 1
            self._note("shadow", repo=c.repo, pr=c.pr, head=c.head_sha[:8], status="unavailable")
            return
        counts["shadow_agree" if comparison.agrees else "shadow_disagree"] += 1
        self._note(
            "shadow",
            repo=c.repo,
            pr=c.pr,
            head=c.head_sha[:8],
            tier=comparison.tier,
            classes=list(comparison.classes),
            playbook=f"{comparison.playbook_action}:{comparison.playbook_reason}",
            policy=f"{comparison.policy_action}:{comparison.policy_reason}",
            agrees=comparison.agrees,
        )

    def _record_outcome(self, c: Candidate, decision: Decision) -> None:
        escalated = decision.action == "escalate"
        head_key = f"{c.repo}#{c.pr}@{c.head_sha}"
        with self._state_lock:
            self._outcomes.append((self._clock(), head_key, escalated, escalated and c.merge_state == "CLEAN"))

    def _window_stats(self, now: datetime) -> tuple[float, int]:
        """(escalation ratio, distinct CLEAN escalated heads); caller holds ``_state_lock``."""
        cutoff = now - self._stall
        decisions = escalated = 0
        clean_heads: set[str] = set()
        for at, head_key, was_escalated, was_clean_escalation in self._outcomes:
            if at < cutoff:
                continue
            decisions += 1
            if was_escalated:
                escalated += 1
            if was_clean_escalation:
                clean_heads.add(head_key)
        ratio = escalated / decisions if decisions else 0.0
        return ratio, len(clean_heads)

    def check_stall(self) -> bool:
        """Alert once per episode: work is indicated, nothing dispatched or armed for ``stall_minutes``.

        Work is indicated by a non-empty queue, a failing data source (depth
        unmeasurable) or an escalation storm (#4773). Post: returns whether the
        service is stalled now; progress or the end of every indication ends the
        episode so a later stall alerts again.
        """
        now = self._clock()
        with self._state_lock:
            progress = max(t for t in (self._started, self._times["dispatch"], self._times["arm"]) if t)
            depth = self._queue_depth
            source_error = self._counts.get("source_error", 0) > 0
            ratio, clean_heads = self._window_stats(now)
            storm = ratio >= STORM_ESCALATION_RATIO and clean_heads >= STORM_CLEAN_HEADS
            pending = depth > 0 or source_error or storm
            stalled = self.enabled and pending and now - progress >= self._stall
            first = stalled and self._stalled_since is None
            self._stalled_since = (self._stalled_since or now) if stalled else None
        if first and self._alert is not None:
            minutes = int((now - progress).total_seconds() // 60)
            cause = (
                f"queue depth {depth}"
                if depth
                else "source error: queue not measurable"
                if source_error
                else f"escalation storm: {ratio:.0%} of decisions across {clean_heads} CLEAN heads"
            )
            try:
                self._alert(
                    "review-arm stalled",
                    f"{cause}; no review dispatched and no PR armed for {minutes} min"
                    f" (host {self.host or 'unknown'}, dry_run={self.dry_run})",
                )
            except Exception:  # noqa: BLE001 — an alert failure must not stop the loop
                log.exception("review-arm stall alert failed")
        return stalled
