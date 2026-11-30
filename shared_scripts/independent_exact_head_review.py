"""Independent exact-head PR acceptance reviews (FIX-NEEDED / PASS at @sha)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

INDEPENDENT_REVIEW_MARKER = "Independent Exact-Head Acceptance Review"

RUNNER_DASHBOARD_BOT_LOGIN = "d-sorg-runner-dashboard[bot]"
TRUSTED_INDEPENDENT_REVIEWER_LOGINS = frozenset({RUNNER_DASHBOARD_BOT_LOGIN})

#: The only verdict that clears a review gate.
ACCEPT_VERDICT = "PASS"
#: Verdicts that object to a head and hold it until it is answered.
VETO_VERDICTS = frozenset({"FIX-NEEDED", "BLOCKED"})
#: A rejecting reviewer's own retraction; it retires their veto and approves nothing.
WITHDRAWN_VERDICT = "WITHDRAWN"

_VERDICT_AT_SHA = re.compile(
    r"(?P<verdict>FIX-NEEDED|BLOCKED|WITHDRAWN|PASS)\s*@(?P<sha>[0-9a-fA-F]{6,40})",
    re.IGNORECASE,
)
_REVIEWER_MODEL = re.compile(
    rf"{re.escape(INDEPENDENT_REVIEW_MARKER)}\s*\([^)]*/\s*`(?P<model>[^`]+)`",
    re.IGNORECASE,
)
_AGENT_MODEL_LABEL = re.compile(r"^agent-model:(.+)$", re.IGNORECASE)
_AGENT_LABEL = re.compile(r"^agent:(.+)$", re.IGNORECASE)
_MODEL_TRAILER = re.compile(r"^Model:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_AGENT_ID_TRAILER = re.compile(r"^Agent-Id:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class IndependentHeadReview:
    verdict: str
    head_sha: str
    reviewer_model: str
    created_at: str
    html_url: str = ""


def normalize_model_token(value: str) -> str:
    return value.strip().lower()


def head_sha_matches(recorded: str, head: str, *, known_shas: Sequence[str] = ()) -> bool:
    rec, act = normalize_model_token(recorded), normalize_model_token(head)
    if not rec or not act:
        return False
    if rec == act:
        return True
    shorter, longer = (rec, act) if len(rec) <= len(act) else (act, rec)
    if len(shorter) < 7 or not longer.startswith(shorter):
        return False
    pool = {normalize_model_token(s) for s in known_shas if normalize_model_token(s)}
    pool.update({rec, act})
    full_shas = {s for s in pool if len(s) == 40}
    if not full_shas:
        return True
    prefix = shorter
    matches = [s for s in full_shas if s.startswith(prefix)]
    return len(matches) == 1


def models_are_independent(author_model: str, reviewer_model: str) -> bool:
    """Independence is by model string (#4249); same model is never accepted."""
    author = normalize_model_token(author_model)
    reviewer = normalize_model_token(reviewer_model)
    if not author or not reviewer:
        return False
    return author != reviewer


def author_model_from_labels(labels: Sequence[str]) -> str:
    for label in labels:
        lowered = label.strip().lower()
        match = _AGENT_MODEL_LABEL.match(lowered)
        if match:
            return match.group(1).strip()
        match = _AGENT_LABEL.match(lowered)
        if match:
            return match.group(1).strip()
    return ""


def author_model_from_commit_messages(messages: Sequence[str]) -> str:
    for message in reversed(messages):
        for pattern in (_MODEL_TRAILER, _AGENT_ID_TRAILER):
            match = pattern.search(message)
            if match:
                return match.group(1).strip()
    return ""


def comment_author_login(item: Mapping[str, Any]) -> str:
    user = item.get("user")
    if isinstance(user, Mapping):
        return str(user.get("login") or "").strip()
    return ""


def is_trusted_independent_reviewer_comment(item: Mapping[str, Any]) -> bool:
    """Only Runner Dashboard App verdict comments count for automerge_guard (#4323)."""
    login = comment_author_login(item)
    if not login:
        return False
    return login.lower() in {name.lower() for name in TRUSTED_INDEPENDENT_REVIEWER_LOGINS}


def parse_independent_review_comment(
    body: str, *, created_at: str = "", html_url: str = ""
) -> IndependentHeadReview | None:
    if INDEPENDENT_REVIEW_MARKER not in body:
        return None
    model_match = _REVIEWER_MODEL.search(body)
    reviewer_model = model_match.group("model").strip() if model_match else ""
    verdict_match = None
    for match in _VERDICT_AT_SHA.finditer(body):
        verdict_match = match
    if verdict_match is None:
        return None
    return IndependentHeadReview(
        verdict=verdict_match.group("verdict").upper(),
        head_sha=verdict_match.group("sha"),
        reviewer_model=reviewer_model,
        created_at=created_at,
        html_url=html_url,
    )


def parse_issue_comments(comments: Sequence[Mapping[str, Any]]) -> list[IndependentHeadReview]:
    rows: list[IndependentHeadReview] = []
    for item in comments:
        if not is_trusted_independent_reviewer_comment(item):
            continue
        body = str(item.get("body") or "")
        parsed = parse_independent_review_comment(
            body,
            created_at=str(item.get("created_at") or ""),
            html_url=str(item.get("html_url") or ""),
        )
        if parsed is not None:
            rows.append(parsed)
    return rows


def parse_github_reviews(reviews: Sequence[Mapping[str, Any]]) -> list[IndependentHeadReview]:
    """Verdict rows from GitHub PR review objects (the REST ``/pulls/{pr}/reviews`` shape).

    A CHANGES_REQUESTED submission is a formal objection bound to its commit whatever
    its body says: the dashboard publishes its own FIX-NEEDED verdict as a
    REQUEST_CHANGES review, so a comment-only read never sees it (#4782). Other states
    contribute only marker verdicts from trusted publishers, the same rule as issue
    comments (#4323). DISMISSED and APPROVED say nothing about an objection.
    """
    rows: list[IndependentHeadReview] = []
    for item in reviews:
        if not isinstance(item, Mapping):
            continue
        state = str(item.get("state") or "").strip().upper()
        body = str(item.get("body") or "")
        created_at = str(item.get("submitted_at") or "")
        html_url = str(item.get("html_url") or "")
        if state == "CHANGES_REQUESTED":
            head_sha = str(item.get("commit_id") or "").strip()
            if not head_sha:
                continue
            model_match = _REVIEWER_MODEL.search(body)
            reviewer_model = model_match.group("model").strip() if model_match else comment_author_login(item)
            rows.append(
                IndependentHeadReview(
                    verdict="FIX-NEEDED",
                    head_sha=head_sha,
                    reviewer_model=reviewer_model,
                    created_at=created_at,
                    html_url=html_url,
                )
            )
            continue
        if state not in {"COMMENTED", "APPROVED"} or not is_trusted_independent_reviewer_comment(item):
            continue
        parsed = parse_independent_review_comment(body, created_at=created_at, html_url=html_url)
        if parsed is not None:
            rows.append(parsed)
    return rows


def independent_review_gate_active(
    reviews: Sequence[IndependentHeadReview],
    *,
    author_model: str,
    labels: Sequence[str] = (),
) -> bool:
    """True when an exact-head independent verdict is required before arm or merge."""
    if reviews:
        return True
    if author_model or author_model_from_labels(labels):
        return True
    return False


def _parse_stamp(stamp: str) -> datetime | None:
    """Parse an ISO-8601 timestamp; naive or unparseable values return ``None`` (fail closed)."""
    text = (stamp or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def withdrawn_reviewer_models(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
) -> frozenset[str]:
    """Reviewers whose named retraction is their last word at ``head_sha`` (normalised tokens).

    An unnamed retraction retires nothing, an undated one retires nothing, and — the
    ordering rule from #4782 — a WITHDRAWN recorded *before* the reviewer's own veto
    never clears it: retraction t=1 then objection t=2 leaves the objection standing.
    A retraction can only retire an objection it postdates.
    """
    latest_withdrawal: dict[str, datetime] = {}
    for row in reviews:
        if row.verdict != WITHDRAWN_VERDICT or not row.reviewer_model or not head_sha_matches(row.head_sha, head_sha):
            continue
        stamp = _parse_stamp(row.created_at)
        if stamp is None:
            continue
        model = normalize_model_token(row.reviewer_model)
        if model not in latest_withdrawal or stamp > latest_withdrawal[model]:
            latest_withdrawal[model] = stamp
    retired = set(latest_withdrawal)
    for row in reviews:
        if row.verdict not in VETO_VERDICTS or not head_sha_matches(row.head_sha, head_sha):
            continue
        model = normalize_model_token(row.reviewer_model)
        if model not in retired:
            continue
        veto_stamp = _parse_stamp(row.created_at)
        if veto_stamp is None or veto_stamp >= latest_withdrawal[model]:
            retired.discard(model)
    return frozenset(retired)


def unresolved_veto_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str = "",
) -> IndependentHeadReview | None:
    """The standing objection at ``head_sha``, or ``None`` when the head is clear.

    Arrival-order ranking lets one shallow PASS erase a detailed objection written against the
    very commit it names, which is how UD#16059 merged (#4778). Only a push (the objection stops
    matching the moved head) or an explicit WITHDRAWN from the same reviewer retires it. Without
    ``author_model`` every named reviewer's objection binds.
    """
    if not head_sha:
        return None
    withdrawn = withdrawn_reviewer_models(reviews, head_sha=head_sha)
    vetoes = [
        row
        for row in reviews
        if row.verdict in VETO_VERDICTS
        and normalize_model_token(row.reviewer_model) not in withdrawn
        and head_sha_matches(row.head_sha, head_sha)
        and (not author_model or models_are_independent(author_model, row.reviewer_model))
    ]
    if not vetoes:
        return None
    return min(vetoes, key=lambda row: row.created_at or "")


def latest_independent_verdict_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
) -> tuple[str | None, str]:
    """The verdict governing ``head_sha`` (a standing objection outranks a later PASS), or (None, detail)."""
    veto = unresolved_veto_at_head(reviews, head_sha=head_sha, author_model=author_model)
    if veto is not None:
        return veto.verdict, veto.html_url
    eligible = [
        row
        for row in reviews
        if row.verdict == ACCEPT_VERDICT
        and models_are_independent(author_model, row.reviewer_model)
        and head_sha_matches(row.head_sha, head_sha)
    ]
    if not eligible:
        return None, "no_independent_verdict_at_head"
    latest = max(eligible, key=lambda row: row.created_at or "")
    return latest.verdict, latest.html_url


def _unbound_fix_needed_reasons(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    known_shas: Sequence[str],
) -> list[str]:
    """Hold reasons for blocking verdicts that cite a SHA this PR never had.

    ``head_sha_matches`` retires a stale verdict on every push because the author
    may have fixed and moved the head. That is fair only while the cited SHA names
    a head the PR actually had; a mistyped or fabricated SHA matches no head, so
    the objection can never be answered by a push and must not silently disappear
    behind a later PASS. The check is inert while ``known_shas`` is empty: without
    head history, a stale verdict and a typo cannot be told apart.
    """
    if not known_shas:
        return []
    reasons: list[str] = []
    for row in reviews:
        if row.verdict not in VETO_VERDICTS or not row.reviewer_model:
            continue
        if author_model and not models_are_independent(author_model, row.reviewer_model):
            continue
        if head_sha_matches(row.head_sha, head_sha):
            continue
        if any(head_sha_matches(row.head_sha, known) for known in known_shas):
            continue
        reasons.append(
            f"independent exact-head review {row.verdict}@{row.head_sha} cites a SHA matching neither "
            f"the current head nor any head in this PR's recorded history "
            f"(possible verdict typo; a push cannot retire it)"
        )
    return reasons


def independent_review_hold_reason(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    labels: Sequence[str] = (),
    unreadable: bool = False,
    known_shas: Sequence[str] = (),
) -> list[str]:
    """Signal 5: independent exact-head verdicts at the current head gate arm and merge.

    ``known_shas`` names the heads this PR has actually had (its current head plus
    the SHAs recorded on its commits). When supplied, an independent FIX-NEEDED
    pinned to a SHA outside that set holds the PR instead of vanishing as if it
    were a stale verdict retired by a push.
    """
    if unreadable:
        return ["independent exact-head review state is unreadable"]
    if not independent_review_gate_active(reviews, author_model=author_model, labels=labels):
        return []
    if not head_sha:
        return ["PR head SHA is unknown; independent exact-head review cannot be verified"]
    unbound = _unbound_fix_needed_reasons(reviews, head_sha=head_sha, author_model=author_model, known_shas=known_shas)
    if not author_model:
        veto = unresolved_veto_at_head(reviews, head_sha=head_sha)
        if veto is not None:
            return [f"independent exact-head review is {veto.verdict} at {head_sha}"]
        return unbound + ["independent exact-head verdict at current head cannot be verified (author model unknown)"]
    verdict, detail = latest_independent_verdict_at_head(reviews, head_sha=head_sha, author_model=author_model)
    if verdict in VETO_VERDICTS:
        return [f"independent exact-head review is {verdict} at {head_sha}"] + unbound
    if verdict == ACCEPT_VERDICT:
        return unbound
    return unbound or [f"no independent exact-head verdict at current head ({detail})"]
