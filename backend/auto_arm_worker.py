"""Event-driven auto-arm worker (#4919).

Applies kill switch, canary, private-host, hold, and same-head gates, then delegates
the only GitHub mutation to ``scripts/safe_arm_pr.py``. One lease per action
type keeps a second process from arming or retoggling at the same time.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from auto_arm_contract import (
    ArmCandidate,
    AutoArmContractError,
    PolicyDecision,
    append_refusal,
    canary_allows,
    daemon_paused,
    decide,
    format_audit_comment,
    hold_refusal_reason,
    load_refusal_keys,
    private_host_blocked,
)
from auto_arm_store import AutoArmStore

log = logging.getLogger("dashboard.auto_arm")

ActionName = Literal["arm", "retoggle"]
AuditSink = Callable[[dict[str, str]], None]
Now = Callable[[], float]


@dataclass(frozen=True)
class DelegateResult:
    """Outcome of one safe_arm_pr invocation. ``ok`` is exit code 0."""

    ok: bool
    detail: str
    exit_code: int = 0


@dataclass(frozen=True)
class ArmCommand:
    """The only command the worker is allowed to hand to the arming script.

    Post: :meth:`argv` names ``safe_arm_pr.py``, pins the head, requires an
    independent PASS and an App token, and contains neither ``--admin`` nor a
    label mutation.
    """

    action: ActionName
    repo: str
    pr: int
    head_sha: str
    event_id: str

    def argv(self, script: Path | None = None) -> list[str]:
        path = script or Path(__file__).resolve().parents[1] / "scripts" / "safe_arm_pr.py"
        flag = "--arm" if self.action == "arm" else "--retoggle"
        argv = [
            sys.executable,
            str(path),
            self.repo,
            str(self.pr),
            flag,
            "--match-head-commit",
            self.head_sha,
            "--event-id",
            self.event_id,
            "--require-pass",
            "--require-app-token",
        ]
        if "--admin" in argv or any("label" in part.casefold() for part in argv):
            raise AutoArmContractError("arm command must not bypass checks or edit labels")
        return argv


@dataclass(frozen=True)
class HandleResult:
    """One worker decision. ``delegated`` is True only after safe_arm_pr ran."""

    outcome: str
    action: str
    reason: str
    delegated: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "outcome": self.outcome,
            "action": self.action,
            "reason": self.reason,
            "delegated": self.delegated,
        }


class AutoArmWorker:
    """Gate, lease, dedupe, and delegate. Does not call ``gh`` itself.

    Pre: ``store`` is open and ``delegate`` returns a :class:`DelegateResult`
    without mutating labels. ``holds`` is the active RD hold list; pass ``[]``
    when the caller already knows there is no auto-arm hold.
    Post: a paused daemon, a private fleet host, a repo outside the canary, a hold, or a
    refused head never calls ``delegate``.
    """

    def __init__(
        self,
        store: AutoArmStore,
        delegate: Callable[[ArmCommand], DelegateResult],
        *,
        env: Mapping[str, str],
        holds: Sequence[Mapping[str, Any]] = (),
        machine: str = "hub",
        holder: str = "auto-arm",
        now: Now | None = None,
        refusals_path: Path | None = None,
        audit_sink: AuditSink | None = None,
        lease_ttl_s: float = 120.0,
    ) -> None:
        self.store = store
        self._delegate = delegate
        self._env = dict(env)
        self._holds = list(holds)
        self._machine = machine
        self._holder = holder
        self._now = now or (lambda: __import__("time").time())
        self._refusals_path = refusals_path
        self._audit_sink = audit_sink
        self._lease_ttl_s = lease_ttl_s

    def handle(self, candidate: ArmCandidate) -> HandleResult:
        """Process one candidate under the gates in the module docstring."""
        paused = self._control_result(candidate)
        if paused is not None:
            return paused
        decision = decide(candidate)
        if decision.action == "skip":
            if decision.reason == "hold":
                self._record_hold_refusal(candidate)
                return HandleResult("hold", "skip", decision.reason, False)
            return HandleResult("skip", "skip", decision.reason, False)
        return self._delegate_action(candidate, decision)

    def reconcile(self, candidates: Sequence[ArmCandidate]) -> list[HandleResult]:
        """Run one deterministic sweep under the single ``reconcile`` lease.

        Pre: the caller supplies complete candidate facts.
        Post: a second holder gets ``lease_busy`` and no candidate is delegated.
        The lease is released before return.
        """
        now = self._now()
        if not self.store.acquire_lease("reconcile", self._holder, now=now, ttl_s=self._lease_ttl_s):
            reason = "reconcile lease held"
            return [HandleResult("lease_busy", "reconcile", reason, False) for _ in candidates]
        try:
            return [self.handle(candidate) for candidate in candidates]
        finally:
            self.store.release_lease("reconcile", self._holder)

    def _control_result(self, candidate: ArmCandidate) -> HandleResult | None:
        if daemon_paused(self._env, self._holds):
            return HandleResult("paused", "skip", "auto-arm daemon paused", False)
        if private_host_blocked(candidate.repo, self._machine):
            return HandleResult("private_host", "skip", "private fleet host is excluded", False)
        if not canary_allows(candidate.repo, self._env):
            return HandleResult("canary", "skip", "repo is outside the canary allowlist", False)
        try:
            file_keys = load_refusal_keys(self._refusals_path) if self._refusals_path is not None else set()
        except AutoArmContractError as exc:
            return HandleResult("refusals_unreadable", "skip", str(exc), False)
        if (
            candidate.evicted
            or candidate.refusal_key() in file_keys
            or candidate.refusal_key() in self.store.refusal_keys()
        ):
            return self._refuse_same_head(candidate)
        return None

    def _refuse_same_head(self, candidate: ArmCandidate) -> HandleResult:
        reason = "unchanged head was evicted or refused; not requeued"
        if self.store.lookup_event(candidate.event_id) is None:
            self.store.claim_event(
                candidate.event_id,
                repo=candidate.repo,
                pr=candidate.pr,
                head_sha=candidate.head_sha,
                action="refuse",
            )
            self.store.remember_refusal(candidate.repo, candidate.pr, candidate.head_sha, reason)
            self.store.finish_event(candidate.event_id, "refused", reason)
            self._audit(candidate, "refuse", "refused_same_head", reason)
        return HandleResult("refused_same_head", "skip", reason, False)

    def _record_hold_refusal(self, candidate: ArmCandidate) -> None:
        """Append one real hold refusal to the arm-refusals ledger (issue 4931).

        Pre: only refusals matched by :func:`hold_refusal_reason` are written;
        author boilerplate never reaches this method as a hold. A ledger write
        failure is logged, never raised: the skip already stands.
        """
        if self._refusals_path is None:
            return
        reason = hold_refusal_reason(candidate)
        if reason is None:
            return
        try:
            append_refusal(
                self._refusals_path,
                repo=candidate.repo,
                pr=candidate.pr,
                head_sha=candidate.head_sha,
                reason=reason,
            )
        except (OSError, ValueError) as exc:
            log.warning("auto-arm could not record refusal for %s#%s: %s", candidate.repo, candidate.pr, exc)

    def _delegate_action(self, candidate: ArmCandidate, decision: PolicyDecision) -> HandleResult:
        action: ActionName = "retoggle" if decision.action == "retoggle" else "arm"
        existing = self.store.lookup_event(candidate.event_id)
        if existing is not None:
            return HandleResult("duplicate", action, f"event already {existing}", False)
        if self.store.already_acted(action, candidate.repo, candidate.pr, candidate.head_sha):
            return HandleResult("already_acted", action, "this head already had this action", False)
        if not self.store.claim_event(
            candidate.event_id, repo=candidate.repo, pr=candidate.pr, head_sha=candidate.head_sha, action=action
        ):
            return HandleResult("duplicate", action, "event claim lost", False)
        if not self.store.acquire_lease(action, self._holder, now=self._now(), ttl_s=self._lease_ttl_s):
            self.store.release_event(candidate.event_id)
            return HandleResult("lease_busy", action, f"{action} lease held", False)
        try:
            command = ArmCommand(action, candidate.repo, candidate.pr, candidate.head_sha, candidate.event_id)
            result = self._delegate(command)
        except Exception as exc:  # noqa: BLE001 — a failed arm must release the lease and the claim
            self.store.release_event(candidate.event_id)
            log.warning("auto-arm delegate failed for %s: %s", candidate.event_id, exc)
            return HandleResult("error", action, str(exc), False)
        else:
            status = action if result.ok else "refused"
            self.store.finish_event(candidate.event_id, status, result.detail)
            if result.ok:
                self.store.remember_success(action, candidate.repo, candidate.pr, candidate.head_sha)
            outcome = "armed" if result.ok and action == "arm" else "retoggled" if result.ok else "refused"
            self._audit(candidate, action, outcome, result.detail)
            return HandleResult(outcome, action, result.detail, True)
        finally:
            self.store.release_lease(action, self._holder)

    def _audit(self, candidate: ArmCandidate, action: str, outcome: str, detail: str) -> None:
        comment = format_audit_comment(
            action=action,
            event_id=candidate.event_id,
            head_sha=candidate.head_sha,
            outcome=outcome,
            detail=detail,
        )
        self.store.record_audit(
            event_id=candidate.event_id,
            repo=candidate.repo,
            pr=candidate.pr,
            head_sha=candidate.head_sha,
            action=action,
            outcome=outcome,
            detail=detail,
        )
        if self._audit_sink is not None:
            self._audit_sink(
                {
                    "event_id": candidate.event_id,
                    "head_sha": candidate.head_sha,
                    "action": action,
                    "outcome": outcome,
                    "comment": comment,
                }
            )
