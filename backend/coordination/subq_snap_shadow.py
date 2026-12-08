"""subq-snap-1.3: read-only PR triage / hold-conflict shadow (#4990).

Observation only: derive an advisory skip reason from the shepherd's GraphQL
snapshot and log how it compares with ``pre_filter_skip_reason``. Never mutate
the node, change a decision, or raise. The shadow also applies
:func:`pr_title_indicates_hold` (which the pre-filter ignores), so
``hold_conflict=true`` measures hold signals the pass is blind to. Scoring is
pure in-memory, so :func:`snap` stays far below the sub-second budget.

DbC: :func:`enabled` (true only for approved tokens) · :func:`from_node`
(integer ``number``; no mutation) · :func:`snap` (pure) · :func:`agrees`
(skip-versus-no-skip only) · :func:`observe_pr` (never raises; one log line
unless the shadow is off).
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from coordination.merge_shepherd_holds import (
    MERGE_SHEPHERD_HOLD_LABELS,
    normalize_hold_label,
    pr_title_indicates_hold,
)

log = logging.getLogger("dashboard.coordination.subq_snap_shadow")

SHADOW_VERSION = "subq-snap-1.3"
ENV_MODE = "SUBQ_SNAP_MODE"
_DEFAULT_MODE = "shadow"
_ON = frozenset({"1", "true", "yes", "on", "shadow"})


class SnapVerdict(StrEnum):
    """Advisory outcomes, ordered by the priority :func:`snap` applies."""

    DRAFT = "draft"
    HELD = "hold"  # not named HOLD: test_merge_shepherd_hold_labels bans hold-token enum names
    RED = "red"
    QUEUED = "queued"
    TRIAGE = "triage"


@dataclass(frozen=True, slots=True)
class SnapInput:
    """Frozen PR facts the shadow is allowed to score."""

    repo: str
    pr: int
    title: str
    labels: tuple[str, ...]
    is_draft: bool
    mergeable: str
    merge_state_status: str
    checks_state: str
    review_decision: str
    in_merge_queue: bool
    has_auto_merge: bool


@dataclass(frozen=True, slots=True)
class SnapSignal:
    """Advisory signal. ``reason`` uses the authoritative reason vocabulary."""

    snapshot: SnapInput
    verdict: SnapVerdict
    reason: str


def enabled() -> bool:
    """Shadow scoring is on unless the env token explicitly turns it off."""
    return os.environ.get(ENV_MODE, _DEFAULT_MODE).strip().lower() in _ON


def _label_names(node: Mapping[str, Any]) -> tuple[str, ...]:
    labels = (node.get("labels") or {}).get("nodes") or []
    return tuple(str(label.get("name") or "") for label in labels if isinstance(label, Mapping) and label.get("name"))


def _checks_state(node: Mapping[str, Any]) -> str:
    commits = (node.get("commits") or {}).get("nodes") or []
    for commit_node in commits:
        commit = commit_node.get("commit") if isinstance(commit_node, Mapping) else None
        rollup = (commit or {}).get("statusCheckRollup") or {}
        state = str(rollup.get("state") or "").upper()
        if state:
            return state
    return "UNKNOWN"


def from_node(node: Mapping[str, Any], *, repo: str) -> SnapInput:
    """Build the frozen snapshot from a merge-shepherd GraphQL PR node.

    Pre: ``node["number"]`` is an integer-convertible PR number.
    Post: ``node`` is not mutated; the snapshot carries only scalar facts.
    """
    queue_entry = node.get("mergeQueueEntry") or {}
    return SnapInput(
        repo=str(repo),
        pr=int(node["number"]),
        title=str(node.get("title") or ""),
        labels=_label_names(node),
        is_draft=bool(node.get("isDraft")),
        mergeable=str(node.get("mergeable") or ""),
        merge_state_status=str(node.get("mergeStateStatus") or "").upper(),
        checks_state=_checks_state(node),
        review_decision=str(node.get("reviewDecision") or "").upper(),
        in_merge_queue=isinstance(queue_entry, Mapping) and queue_entry.get("position") is not None,
        has_auto_merge=node.get("autoMergeRequest") is not None,
    )


def snap(node: Mapping[str, Any], *, repo: str) -> SnapSignal:
    """Score one PR snapshot. Pure; the authoritative order of checks is mirrored.

    Post: the first matching rule wins, in the same order the pass applies
    them (draft, hold, changes requested, merge state, checks) so a comparison
    against the authoritative reason is meaningful.
    """
    snapshot = from_node(node, repo=repo)

    if snapshot.is_draft:
        return SnapSignal(snapshot, SnapVerdict.DRAFT, "draft")

    for name in snapshot.labels:
        normalized = normalize_hold_label(name)
        if normalized in MERGE_SHEPHERD_HOLD_LABELS:
            return SnapSignal(snapshot, SnapVerdict.HELD, f"label_{normalized.replace('-', '_')}")
    if pr_title_indicates_hold(snapshot.title):
        return SnapSignal(snapshot, SnapVerdict.HELD, "title_hold")

    if snapshot.review_decision == "CHANGES_REQUESTED":
        return SnapSignal(snapshot, SnapVerdict.RED, "changes_requested")
    if snapshot.merge_state_status and snapshot.merge_state_status != "CLEAN":
        return SnapSignal(snapshot, SnapVerdict.RED, f"merge_state_{snapshot.merge_state_status.lower()}")
    if snapshot.checks_state == "FAILURE":
        return SnapSignal(snapshot, SnapVerdict.RED, "checks_failed")
    if snapshot.checks_state == "ERROR":
        return SnapSignal(snapshot, SnapVerdict.RED, "checks_error")

    if snapshot.in_merge_queue or snapshot.has_auto_merge:
        return SnapSignal(snapshot, SnapVerdict.QUEUED, "")
    return SnapSignal(snapshot, SnapVerdict.TRIAGE, "")


def agrees(signal: SnapSignal, authoritative_reason: str) -> bool:
    """True when both sides agree on skip-versus-no-skip.

    Post: reason wording is not compared, only whether each side skipped, so a
    hub hold and a hold label count as agreement.
    """
    shadow_skips = signal.reason != ""
    filter_skips = str(authoritative_reason).strip() != ""
    return shadow_skips == filter_skips


def _render(fields: Mapping[str, Any]) -> str:
    return " ".join(f"{key}={str(value).replace(' ', '_') or '-'}" for key, value in fields.items())


def _pr_for_log(node: Mapping[str, Any]) -> str:
    try:
        return str(int(node.get("number")))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "-"


def observe_pr(*, repo: str, node: Mapping[str, Any], authoritative_reason: str = "") -> SnapSignal | None:
    """Log one advisory comparison. Never raises; never mutates ``node``.

    Pre: ``authoritative_reason`` is the pass's own pre-filter result.
    Post: one structured ``subq_snap`` line (or a ``fail_open=true`` warning),
    and ``node`` is unchanged.
    """
    if not enabled():
        return None

    started = time.perf_counter()
    try:
        signal = snap(node, repo=repo)
    except Exception as exc:  # noqa: BLE001 - observation must fail open
        log.warning(
            "subq_snap %s",
            _render(
                {
                    "version": SHADOW_VERSION,
                    "repo": repo,
                    "pr": _pr_for_log(node),
                    "verdict": "-",
                    "reason": "-",
                    "authoritative": authoritative_reason or "-",
                    "agree": "-",
                    "hold_conflict": "-",
                    "elapsed_ms": f"{(time.perf_counter() - started) * 1000:.2f}",
                    "fail_open": "true",
                    "error": type(exc).__name__,
                }
            ),
        )
        return None

    hold_conflict = signal.verdict is SnapVerdict.HELD and str(authoritative_reason).strip() == ""
    log.info(
        "subq_snap %s",
        _render(
            {
                "version": SHADOW_VERSION,
                "repo": repo,
                "pr": signal.snapshot.pr,
                "verdict": signal.verdict.value,
                "reason": signal.reason or "-",
                "authoritative": authoritative_reason or "-",
                "agree": "true" if agrees(signal, authoritative_reason) else "false",
                "hold_conflict": "true" if hold_conflict else "false",
                "elapsed_ms": f"{(time.perf_counter() - started) * 1000:.2f}",
                "fail_open": "false",
            }
        ),
    )
    return signal
