"""Pure auto-arm decisions for the event-driven worker (#4919).

No GitHub writes and no arming. The only mutation path is
``scripts/safe_arm_pr.py``, which delegates to ``scripts/automerge_guard.py``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from coordination.merge_shepherd_holds import OWNER_HOLD_PHRASES as OWNER_HOLD_VOCABULARY
from coordination.merge_shepherd_holds import owner_hold_phrase
from head_sha import FULL_SHA_CHARS, is_head_sha
from private_topology_guard import _BLOCKED_HOSTNAME_TOKENS as _PRIVATE_HOSTS

Action = Literal["arm", "retoggle", "skip"]

RECONCILE_MIN_S = 600
RECONCILE_MAX_S = 900
DEFAULT_RECONCILE_INTERVAL_S = 720
DAEMON_ENABLED_ENV = "AUTO_ARM_DAEMON_ENABLED"
CANARY_REPOS_ENV = "AUTO_ARM_CANARY_REPOS"
RECONCILE_INTERVAL_ENV = "AUTO_ARM_RECONCILE_INTERVAL_S"
RD_HOLD_ID = "auto-arm-daemon"
RD_HOLD_MARKER = "AUTO_ARM_DAEMON"
CLEAN_STATES = frozenset({"clean", "has_hooks"})
HOLD_LABELS = frozenset(
    {
        "do-not-merge",
        "blocked",
        "needs-owner",
        "needs-canonical-model",
        "hold",
        "do-not-arm",
        "needs-human-review",
    }
)
_DO_NOT_ARM = "do-not-arm"
#: Every phrase that marks a real owner hold in a PR body (#5369). The verb
#: phrases are the canonical vocabulary both gates read; the hyphenated label
#: tokens hold only in an explicit directive position (#5108). Author boilerplate
#: such as "Do not arm (this head)" is not a hold (#4931), so bare ``do not arm``
#: is deliberately absent here.
OWNER_HOLD_PHRASES: tuple[str, ...] = (*OWNER_HOLD_VOCABULARY, "needs-owner", _DO_NOT_ARM)
_HOLD_LABEL_TOKENS = tuple(phrase for phrase in OWNER_HOLD_PHRASES if "-" in phrase)
_REPO = re.compile(r"^[^/\s]+/[^/\s]+$")
_AUDIT_MARKER = "<!-- auto-arm-audit #4919 -->"
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


class AutoArmContractError(ValueError):
    """A precondition or postcondition of the auto-arm contract failed."""


@dataclass(frozen=True)
class PolicyDecision:
    """What the worker may ask the arming script to do.

    Pre: ``action`` is ``arm``, ``retoggle``, or ``skip``.
    Post: ``skip`` performs no delegate call.
    """

    action: Action
    reason: str


@dataclass(frozen=True)
class ArmCandidate:
    """One PR head the worker may consider. Facts are supplied by the caller.

    Pre: ``repo`` is ``owner/name``, ``pr`` is positive, ``head_sha`` is 40 hex
    characters, and ``event_id`` is a single non-empty line.
    Post: the object is immutable. ``in_merge_queue is None`` means unknown and
    must not be treated as "not queued".
    """

    event_id: str
    repo: str
    pr: int
    head_sha: str
    mergeable_state: str = ""
    checks_green: bool = False
    draft: bool = False
    is_open: bool = True
    labels_known: bool = True
    hold_labels: tuple[str, ...] = ()
    body: str = ""
    auto_merge_on: bool = False
    in_merge_queue: bool | None = None
    auto_merge_enabled_at: str | None = None
    approved_at: str | None = None
    evicted: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id.strip() or "\n" in self.event_id:
            raise AutoArmContractError("event_id must be a single non-empty line")
        if not _REPO.match(self.repo):
            raise AutoArmContractError("repo must be owner/name")
        if self.pr <= 0:
            raise AutoArmContractError("pr must be positive")
        if not is_head_sha(self.head_sha, min_chars=FULL_SHA_CHARS, max_chars=FULL_SHA_CHARS):
            raise AutoArmContractError("head_sha must be a 40-character hex SHA")
        if self.in_merge_queue is not None and not isinstance(self.in_merge_queue, bool):
            raise AutoArmContractError("in_merge_queue must be bool or unknown")

    def refusal_key(self) -> tuple[str, int, str]:
        """Canonical same-head key. Post: repo and SHA are casefolded."""
        return (self.repo.casefold(), self.pr, self.head_sha.casefold())


def daemon_paused(env: Mapping[str, str], holds: Sequence[Mapping[str, Any]]) -> bool:
    """True when the kill switch or an RD auto-arm hold forbids daemon writes.

    Pre: ``env`` is a string mapping. An active hold with id ``auto-arm-daemon``
    or text containing ``AUTO_ARM_DAEMON`` pauses writes.
    Post: ``AUTO_ARM_DAEMON_ENABLED=0`` pauses even if no hold is present.
    Unset defaults to enabled; the canary allowlist is a separate gate.
    """
    flag = env.get(DAEMON_ENABLED_ENV, "1").strip().casefold()
    if flag in {"0", "false", "no", "off"}:
        return True
    for hold in holds:
        if hold.get("active", True) is False:
            continue
        if str(hold.get("id") or "") == RD_HOLD_ID:
            return True
        if RD_HOLD_MARKER in str(hold.get("text") or ""):
            return True
    return False


def _private_hosts() -> frozenset[str]:
    """Hostnames the fleet keeps out of tracked source. Post: casefolded tokens."""
    return _PRIVATE_HOSTS


def private_host_blocked(repo: str, machine: str) -> bool:
    """True when the machine or the repo short name is a private fleet host.

    Those hosts are never armed and are never a canary, including when listed.
    """
    blocked = _private_hosts()
    if machine.strip().casefold() in blocked:
        return True
    short = repo.rsplit("/", 1)[-1].casefold()
    return short in blocked or repo.casefold() in blocked


def canary_allows(repo: str, env: Mapping[str, str]) -> bool:
    """True when ``repo`` is on the non-empty canary allowlist.

    Pre: names are comma-separated full names or short names.
    Post: an empty allowlist allows nothing. A private fleet host is never allowed.
    """
    if private_host_blocked(repo, ""):
        return False
    raw = env.get(CANARY_REPOS_ENV, "")
    parts = (part.strip() for part in raw.split(","))
    blocked = _private_hosts()
    allowed = {part.casefold() for part in parts if part and part.casefold() not in blocked}
    if not allowed:
        return False
    short = repo.rsplit("/", 1)[-1].casefold()
    return short in allowed or repo.casefold() in allowed


def reconcile_interval_s(env: Mapping[str, str]) -> int:
    """Deterministic reconcile period in seconds, bounded to 10–15 minutes.

    Pre: the env value, when set, is an integer.
    Post: the result is inside ``[600, 900]``. The default is 720. Out-of-range
    values raise rather than being clamped.
    """
    raw = str(env.get(RECONCILE_INTERVAL_ENV, str(DEFAULT_RECONCILE_INTERVAL_S))).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise AutoArmContractError("reconcile interval must be an integer number of seconds") from exc
    if value < RECONCILE_MIN_S or value > RECONCILE_MAX_S:
        raise AutoArmContractError(f"reconcile interval {value}s is outside {RECONCILE_MIN_S}-{RECONCILE_MAX_S}s")
    return value


def load_refusal_keys(path: Path) -> set[tuple[str, int, str]]:
    """Load ``arm-refusals.json`` same-head keys.

    Pre: a missing file means there are no refusals.
    Post: keys are ``(repo.casefold(), pr, head_sha.casefold())``, read from
    either the ``{"refusals": [...]}`` shape or the keyed ledger shape written by
    :func:`append_refusal`. A present file that is not JSON, or whose
    ``refusals`` value is not a list, raises ``AutoArmContractError`` so the
    worker fails closed.
    """
    if not path.exists():
        return set()
    data = _read_ledger(path)
    rows: Any
    if isinstance(data, dict):
        rows = data["refusals"] if "refusals" in data else list(data.values())
    else:
        rows = data
    if not isinstance(rows, list):
        raise AutoArmContractError("arm-refusals refusals must be a list")
    keys: set[tuple[str, int, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        repo = str(row.get("repo") or "")
        try:
            pr = int(row.get("pr") or 0)
        except (TypeError, ValueError):
            continue
        sha = str(row.get("head_sha") or row.get("head") or "")
        if repo and pr > 0 and sha:
            keys.add((repo.casefold(), pr, sha.casefold()))
    return keys


def refusal_key(repo: str, pr: int, head_sha: str) -> str:
    """Ledger key for one head. Post: SHA is the 12-character prefix."""
    return f"{repo}#{pr}@{head_sha[:12]}"


def _read_ledger(path: Path) -> Any:
    """Parse ``arm-refusals.json``, raising ``AutoArmContractError`` when unreadable."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AutoArmContractError(f"arm-refusals unreadable: {exc}") from exc


def _write_json_atomic(path: Path, data: Any) -> None:
    """Replace ``path`` with ``data`` atomically, never leaving a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f"{path.name}.", suffix=".tmp", delete=False
    )
    temp = Path(handle.name)
    try:
        with handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _same_refusal(row: Mapping[str, Any], repo: str, pr: int, head_sha: str) -> bool:
    """True when a flat-list row names the same ``owner/name#pr@sha`` head."""
    try:
        row_pr = int(row.get("pr") or 0)
    except (TypeError, ValueError):
        return False
    row_repo = str(row.get("repo") or "")
    row_sha = str(row.get("head_sha") or row.get("head") or "")
    return row_repo.casefold() == repo.casefold() and row_pr == pr and row_sha.casefold() == head_sha.casefold()


def append_refusal(
    path: Path,
    *,
    repo: str,
    pr: int,
    head_sha: str,
    reason: str,
    ejected_at: str | None = None,
) -> bool:
    """Append one real refusal to ``arm-refusals.json`` and report whether it wrote.

    Pre: a reason starting with ``author handoff:`` is author boilerplate, not a
    refusal, and is never stored. ``ejected_at`` is the queue's own removal stamp
    when the refusal came from a ``github-merge-queue[bot]`` ejection (#4994).
    Post: an existing head is left unchanged, new heads are appended, and the
    file is never sorted. Whichever shape the ledger already has — keyed rows or
    a flat ``{"refusals": [...]}`` list — is preserved. The write is atomic, and
    an unreadable ledger raises rather than clobbering refusals this run cannot
    see. A refusal that is not written never creates the file.
    """
    if reason.strip().casefold().startswith("author handoff:"):
        return False
    data: Any = {}
    if path.exists():
        data = _read_ledger(path)
    row: dict[str, Any] = {
        "repo": repo,
        "pr": pr,
        "head_sha": head_sha,
        "reason": reason,
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    if ejected_at:
        row["ejected_at"] = ejected_at
    if isinstance(data, list):
        if any(isinstance(item, Mapping) and _same_refusal(item, repo, pr, head_sha) for item in data):
            return False
        data.append(row)
    elif isinstance(data, dict):
        flat = data.get("refusals")
        if flat is not None:
            if not isinstance(flat, list):
                raise AutoArmContractError("arm-refusals refusals must be a list")
            if any(isinstance(item, Mapping) and _same_refusal(item, repo, pr, head_sha) for item in flat):
                return False
            flat.append(row)
        else:
            if refusal_key(repo, pr, head_sha) in data:
                return False
            data[refusal_key(repo, pr, head_sha)] = row
    else:
        raise AutoArmContractError("arm-refusals must be a JSON object or list")
    _write_json_atomic(path, data)
    return True


def _parse_time(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _enabled_before(enabled_at: str | None, approved_at: str | None) -> bool:
    """True only when both stamps parse and auto-merge was enabled strictly earlier."""
    if not enabled_at or not approved_at:
        return False
    try:
        return _parse_time(enabled_at) < _parse_time(approved_at)
    except ValueError:
        return False


def _strip_markdown_code(body: str) -> str:
    """Remove fenced code blocks and paired inline code spans; leave unclosed spans intact."""
    without_fences = _FENCED_CODE_RE.sub(" ", body)
    return _INLINE_CODE_RE.sub(" ", without_fences)


def _label_token_is_directive(lowered: str, phrase: str) -> bool:
    """True when a hyphenated hold label is used as a directive, not mentioned in prose (#5108).

    Directive positions: line or sentence start (optionally after markdown
    markers or ``please``), after a short ``Label:`` prefix such as ``HOLD:``
    or ``Status:``, or after an unmatched backtick (malformed code span, so
    fail closed). A mid-sentence prose mention of the label does not count.
    """
    token = re.escape(phrase)
    lead = r"[ \t]*(?:[#>\-*+]+[ \t]*)*(?:\d+[.)][ \t]*)?(?:\*\*|__)?"
    patterns = (
        rf"(?m)^{lead}(?:please[ \t]+|kindly[ \t]+)?{token}\b",
        rf"(?m)^{lead}[a-z][a-z \-]{{0,30}}?(?:\*\*|__)?[ \t]*:[ \t]*(?:\*\*|__)?[ \t]*(?:please[ \t]+)?{token}\b",
        rf"[.!?][ \t]+(?:please[ \t]+|kindly[ \t]+)?{token}\b",
    )
    if any(re.search(pattern, lowered) for pattern in patterns):
        return True
    return any("`" in line[: line.find(phrase)] for line in lowered.splitlines() if phrase in line)


def body_hold_phrase(body: str) -> str | None:
    """Return the first :data:`OWNER_HOLD_PHRASES` hold outside markdown code, else ``None``.

    Verb phrases (``do not merge``, ``hold this``, ...) hold as the canonical
    vocabulary defines them: declarative ones anywhere, imperative ones only in
    directive position. Hyphenated label tokens (``needs-owner``, ``do-not-arm``)
    hold only in an explicit directive position (#5108); prose describing the
    hold-label vocabulary is not a hold.
    """
    lowered = _strip_markdown_code(body).casefold()
    phrase = owner_hold_phrase(lowered)
    if phrase is not None:
        return phrase
    for token in _HOLD_LABEL_TOKENS:
        if _label_token_is_directive(lowered, token):
            return token
    return None


def _matched_hold_label(candidate: ArmCandidate) -> str | None:
    labels = {label.strip().casefold() for label in candidate.hold_labels}
    matched = sorted(labels & HOLD_LABELS)
    return matched[0] if matched else None


def hold_refusal_reason(candidate: ArmCandidate) -> str | None:
    """Return the ledger reason when the candidate is refused by a real hold.

    Post: ``None`` when nothing holds the PR; author boilerplate such as
    "Do not arm (this head)" never holds and is never a reason (issue 4931).
    """
    label = _matched_hold_label(candidate)
    if label is not None:
        return f"REFUSED label_hold: matched '{label}'"
    phrase = body_hold_phrase(candidate.body)
    if phrase is not None:
        return f"REFUSED body_hold: matched '{phrase}'"
    return None


def _has_hold(candidate: ArmCandidate) -> bool:
    return hold_refusal_reason(candidate) is not None


def decide(candidate: ArmCandidate) -> PolicyDecision:
    """Choose arm, retoggle, or skip from caller-supplied facts.

    Pre: ``candidate`` satisfies :class:`ArmCandidate`.
    Post: ``retoggle`` only when auto-merge is on, the PR is known to be outside
    the merge queue, and auto-merge was enabled before approval. Unknown queue
    membership never selects ``retoggle``. ``arm`` requires an open non-draft PR,
    known labels, no hold label and no owner-hold body phrase, green checks, and
    mergeable state ``CLEAN`` or ``HAS_HOOKS``. This function does not arm.
    """
    if candidate.evicted:
        return PolicyDecision("skip", "refused_same_head")
    if not candidate.is_open or candidate.draft:
        return PolicyDecision("skip", "not open")
    if not candidate.labels_known:
        return PolicyDecision("skip", "labels unknown")
    if _has_hold(candidate):
        return PolicyDecision("skip", "hold")
    clean = candidate.mergeable_state.casefold() in CLEAN_STATES
    if not clean or not candidate.checks_green:
        return PolicyDecision("skip", "checks")
    if candidate.auto_merge_on:
        proven = candidate.in_merge_queue is False and _enabled_before(
            candidate.auto_merge_enabled_at, candidate.approved_at
        )
        if proven:
            return PolicyDecision("retoggle", "pre-approval auto-merge is outside the merge queue")
        return PolicyDecision("skip", "auto-merge state is not a proven pre-approval retoggle")
    return PolicyDecision("arm", "eligible")


def format_audit_comment(*, action: str, event_id: str, head_sha: str, outcome: str, detail: str) -> str:
    """Structured audit body. Post: contains the event id and the head SHA."""
    return (
        f"{_AUDIT_MARKER}\n"
        f"action: {action}\n"
        f"event_id: {event_id}\n"
        f"head_sha: {head_sha}\n"
        f"outcome: {outcome}\n"
        f"detail: {detail}\n"
    )


def compare_serving_sha(serving: str, origin_main: str | None) -> dict[str, Any]:
    """Compare the hub process SHA with ``origin/main``.

    Post: ``serving_matches_origin_main`` is True only when both values are hex
    SHAs and one is equal to or a unique prefix (at least 7 characters) of the other.
    ``unknown`` never matches.
    """
    serving_norm = (serving or "").strip() or "unknown"
    origin = (origin_main or "").strip()
    return {
        "serving_sha": serving_norm,
        "origin_main_sha": origin or None,
        "serving_matches_origin_main": _sha_match(serving_norm, origin),
    }


def _sha_match(serving: str, origin: str) -> bool:
    if serving.casefold() == "unknown" or not origin:
        return False
    left, right = serving.casefold(), origin.casefold()
    if any(char not in "0123456789abcdef" for char in left + right):
        return False
    if left == right:
        return True
    short, long = (left, right) if len(left) <= len(right) else (right, left)
    return len(short) >= 7 and long.startswith(short)


def _as_map(value: Any) -> Mapping[str, Any]:
    """Return ``value`` when it is a mapping, otherwise an empty mapping."""
    if isinstance(value, Mapping):
        return value
    return {}


def _as_list(value: Any) -> list[Any]:
    """Return ``value`` when it is a list, otherwise an empty list."""
    if isinstance(value, list):
        return value
    return []


def _repo_of(payload: Mapping[str, Any]) -> str:
    repo = _as_map(payload.get("repository"))
    full = str(repo.get("full_name") or "")
    if full:
        return full
    owner = _as_map(repo.get("owner"))
    login = str(owner.get("login") or "")
    name = str(repo.get("name") or "")
    return f"{login}/{name}" if login and name else ""


def _labels(pr: Mapping[str, Any]) -> tuple[bool, tuple[str, ...]]:
    if "labels" not in pr:
        return False, ()
    raw = pr.get("labels") or []
    names: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, Mapping):
                names.append(str(item.get("name") or ""))
            else:
                names.append(str(item))
    return True, tuple(name for name in names if name)


def _candidate(
    *,
    event_id: str,
    repo: str,
    pr: Mapping[str, Any],
    head_sha: str,
    approved_at: str | None,
) -> ArmCandidate | None:
    try:
        number = int(pr.get("number") or 0)
    except (TypeError, ValueError):
        return None
    known, labels = _labels(pr)
    mergeable = str(pr.get("mergeable_state") or "")
    auto = pr.get("auto_merge")
    enabled_at = None
    if isinstance(auto, Mapping):
        enabled_at = str(auto.get("enabled_at") or auto.get("enabledAt") or "") or None
    in_queue: bool | None
    if "in_merge_queue" in pr:
        in_queue = bool(pr.get("in_merge_queue"))
    else:
        in_queue = None
    state = str(pr.get("state") or "")
    try:
        return ArmCandidate(
            event_id=event_id,
            repo=repo,
            pr=number,
            head_sha=head_sha,
            mergeable_state=mergeable,
            checks_green=mergeable.casefold() in CLEAN_STATES,
            draft=bool(pr.get("draft", True)),
            is_open=state.casefold() == "open",
            labels_known=known,
            hold_labels=labels,
            body=str(pr.get("body") or ""),
            auto_merge_on=auto is not None,
            in_merge_queue=in_queue,
            auto_merge_enabled_at=enabled_at,
            approved_at=approved_at,
            evicted=bool(pr.get("evicted", False)),
        )
    except AutoArmContractError:
        return None


def candidates_from_github(event: str, delivery_id: str, payload: Mapping[str, Any]) -> list[ArmCandidate]:
    """Flatten a ``pull_request_review`` or ``check_suite`` delivery into candidates.

    Pre: ``delivery_id`` is the GitHub delivery id. Other event names return an empty list.
    Post: every returned candidate has an event id derived from the delivery id and PR
    number, so a redelivery dedupes and two PRs in one suite do not share a key.
    Missing labels stay unknown (the worker must not arm). Queue membership stays
    unknown unless the payload says ``in_merge_queue``.
    """
    if not delivery_id.strip() or not isinstance(payload, Mapping):
        return []
    name = event.strip()
    repo = _repo_of(payload)
    if name == "pull_request_review":
        if payload.get("action") != "submitted":
            return []
        pr = payload.get("pull_request")
        if not isinstance(pr, Mapping):
            return []
        head = _as_map(pr.get("head"))
        review = _as_map(payload.get("review"))
        approved = str(review.get("submitted_at") or "") or None
        built = _candidate(
            event_id=f"{delivery_id}:{pr.get('number')}",
            repo=repo,
            pr=pr,
            head_sha=str(head.get("sha") or ""),
            approved_at=approved,
        )
        return [built] if built is not None else []
    if name == "check_suite":
        if payload.get("action") != "completed":
            return []
        suite = _as_map(payload.get("check_suite"))
        if str(suite.get("conclusion") or "").casefold() != "success":
            return []
        found: list[ArmCandidate] = []
        for pr in _as_list(suite.get("pull_requests")):
            if not isinstance(pr, Mapping):
                continue
            head = _as_map(pr.get("head"))
            sha = str(head.get("sha") or suite.get("head_sha") or "")
            built = _candidate(
                event_id=f"{delivery_id}:{pr.get('number')}",
                repo=repo,
                pr=pr,
                head_sha=sha,
                approved_at=None,
            )
            if built is not None:
                found.append(built)
        return found
    return []
