"""Independent exact-head PR acceptance reviews (FIX-NEEDED / PASS at @sha)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

INDEPENDENT_REVIEW_MARKER = "Independent Exact-Head Acceptance Review"

#: Provider family of every fleet reviewer App bot login (RD #4804, replay of UD #16080).
FLEET_REVIEWER_PROVIDER_FAMILIES: dict[str, str] = {
    "d-sorgclaudeagent[bot]": "anthropic",
    "d-sorgcodexagent[bot]": "openai",
    "d-sorggeminiagent[bot]": "google",
}

#: Provider ids and lane-id words that name a family, mirroring ``staff.review.PROVIDER_FAMILY``.
_AUTHOR_PROVIDER_TOKENS: dict[str, str] = {
    "claude": "anthropic",
    "anthropic": "anthropic",
    "codex": "openai",
    "gpt": "openai",
    "openai": "openai",
    "gemini": "google",
    "agy": "google",
    "antigravity": "google",
    "google": "google",
    "cursor": "cursor",
    "qwen": "alibaba",
    "alibaba": "alibaba",
    "grok": "xai",
    "xai": "xai",
    "deepseek": "deepseek",
}

#: The only verdict that clears a review gate.
ACCEPT_VERDICT = "PASS"
#: Verdicts that object to a head and hold it until it is answered (#4884: BLOCKED, not
#: WITHDRAWN retirement — the sync bundle carries the veto precedence only; RM ports the
#: retirement ledger with its own #4782/#4818 backfill).
VETO_VERDICTS = frozenset({"FIX-NEEDED", "BLOCKED"})

_VERDICT_AT_SHA = re.compile(
    r"(?P<verdict>FIX-NEEDED|BLOCKED|PASS)\s*@(?P<sha>[0-9a-fA-F]{6,40})",
    re.IGNORECASE,
)
#: Structured backend verdict line, mirroring ``staff.review.parse_review_verdict``
#: (RD #4805 replay, #4884).
_STAFF_RESULT = re.compile(
    r"STAFF_RESULT:\s*(?:review\s+(?P<word>approve|changes|escalate)"
    r"|independent_review\s+(?P<std>PASS|FIX-NEEDED))"
    r"\s+#(?P<pr>\d+)\s+@(?P<sha>[0-9a-fA-F]{7,40})\b",
    re.IGNORECASE,
)
_FENCED_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_QUOTED_LINE = re.compile(r"(?m)^\s*>.*$")
_REVIEWER_MODEL = re.compile(
    rf"{re.escape(INDEPENDENT_REVIEW_MARKER)}[ \t]*\([^()/\r\n]+/[ \t]*"
    r"(?:`(?P<qualified>[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)?)`"
    r"|(?P<model>[a-z0-9][a-z0-9._-]*))[ \t]*\)",
    re.IGNORECASE,
)
_AGENT_MODEL_LABEL = re.compile(r"^agent-model:(.+)$", re.IGNORECASE)
_AGENT_LABEL = re.compile(r"^agent:(.+)$", re.IGNORECASE)
_MODEL_TRAILER = re.compile(r"^Model:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_AGENT_ID_TRAILER = re.compile(r"^Agent-Id:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


def _matched_reviewer_model(match: re.Match[str] | None) -> str:
    """The model token a marker heading matched — qualified form included — or ``""``."""
    if match is None:
        return ""
    return (match.group("qualified") or match.group("model") or "").strip()


@dataclass(frozen=True)
class IndependentHeadReview:
    verdict: str
    head_sha: str
    reviewer_model: str
    created_at: str
    html_url: str = ""
    reviewer_login: str = ""


def normalize_model_token(value: str) -> str:
    return value.strip().lower()


def head_sha_matches(recorded: str, head: str) -> bool:
    rec, act = normalize_model_token(recorded), normalize_model_token(head)
    if not rec or not act:
        return False
    if rec == act:
        return True
    shorter, longer = (rec, act) if len(rec) <= len(act) else (act, rec)
    return len(shorter) >= 7 and longer.startswith(shorter)


def _bare_model_id(value: str) -> str:
    """Model id without any provider prefix: ``agy/gemini-4-neon-high`` -> ``gemini-4-neon-high``."""
    return normalize_model_token(value).rsplit("/", 1)[-1]


def models_are_independent(author_model: str, reviewer_model: str) -> bool:
    """Independence is by bare model id (#4249); same model is never accepted.

    A provider prefix (``anthropic/``, ``agy/``) on either side does not make the
    same model a different one (PR 5334 review).
    """
    author = _bare_model_id(author_model)
    reviewer = _bare_model_id(reviewer_model)
    if not author or not reviewer:
        return False
    return author != reviewer


#: The hub App relays other providers' verdicts; trusted to publish, names no provider.
_HUB_RELAY_LOGIN = "d-sorg-runner-dashboard[bot]"


def reviewer_login_family(login: str) -> str:
    """Provider family of a fleet reviewer App bot; ``""`` for any other login."""
    return FLEET_REVIEWER_PROVIDER_FAMILIES.get((login or "").strip().lower(), "")


def author_provider_family(author_model: str) -> str:
    """Provider family named by an author's declared model or lane id, or ``""``."""
    for token in re.split(r"[^a-z0-9]+", normalize_model_token(author_model)):
        family = _AUTHOR_PROVIDER_TOKENS.get(token)
        if family:
            return family
    return ""


def comment_author_login(item: Mapping[str, Any]) -> str:
    user = item.get("user")
    if isinstance(user, Mapping):
        return str(user.get("login") or "").strip()
    return ""


def verdict_is_independent(row: IndependentHeadReview, author_model: str) -> bool:
    """Whether a verdict row stands independent of the PR author's declared lane.

    Model string first (#4249); when the marker names no parseable model token, the
    reviewer's authenticated App login family decides — the unforgeable axis the merge
    shepherd gates on (AD#5933 replay, #4884). A login naming no family stays inert.
    """
    if models_are_independent(author_model, row.reviewer_model):
        return True
    reviewer_family = reviewer_login_family(row.reviewer_login)
    author_family = author_provider_family(author_model)
    return bool(reviewer_family and author_family and reviewer_family != author_family)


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


def parse_independent_review_comment(
    body: str,
    *,
    created_at: str = "",
    html_url: str = "",
    reviewer_login: str = "",
) -> IndependentHeadReview | None:
    # Mirror of the shared parser: model, verdict, and head are one block, so a
    # quoted earlier marker cannot lend its model to a later PASS (RM #3140).
    idx = body.rfind(INDEPENDENT_REVIEW_MARKER)
    if idx < 0:
        return None
    segment = body[idx:]
    # The last marker block alone declares the reviewer; match anchors at the
    # block start so a later case-variant heading cannot hijack the model.
    model_match = _REVIEWER_MODEL.match(segment)
    reviewer_model = _matched_reviewer_model(model_match)
    verdict_match = _VERDICT_AT_SHA.search(segment)
    if verdict_match is None:
        return None
    return IndependentHeadReview(
        verdict=verdict_match.group("verdict").upper(),
        head_sha=verdict_match.group("sha"),
        reviewer_model=reviewer_model,
        created_at=created_at,
        html_url=html_url,
        reviewer_login=reviewer_login,
    )


def parse_staff_result_comment(
    body: str,
    *,
    pr_number: int | None = None,
    created_at: str = "",
    html_url: str = "",
    reviewer_login: str = "",
) -> IndependentHeadReview | None:
    """Structured ``STAFF_RESULT`` verdict line without a marker header (#4884, RD#4805).

    An objection (``changes`` / ``FIX-NEEDED``) yields a blocking row modelled on the
    shepherd's comment gate; an approval yields a PASS row only when the App login
    authenticates a provider family. ``escalate`` and another PR's line yield nothing.
    """
    text = _QUOTED_LINE.sub("", _FENCED_BLOCK.sub("", body or ""))
    match = None
    for line in reversed(text.splitlines()):
        match = _STAFF_RESULT.search(line)
        if match is not None:
            break
    if match is None:
        return None
    if pr_number is not None and int(match.group("pr")) != int(pr_number):
        return None
    word = (match.group("word") or match.group("std") or "").lower()
    if word == "escalate":
        return None
    sha = match.group("sha").lower()
    if word in {"changes", "fix-needed"}:
        return IndependentHeadReview(
            verdict="FIX-NEEDED",
            head_sha=sha,
            reviewer_model=reviewer_login,
            created_at=created_at,
            html_url=html_url,
            reviewer_login=reviewer_login,
        )
    if not reviewer_login_family(reviewer_login):
        return None
    return IndependentHeadReview(
        verdict=ACCEPT_VERDICT,
        head_sha=sha,
        reviewer_model=reviewer_login,
        created_at=created_at,
        html_url=html_url,
        reviewer_login=reviewer_login,
    )


def parse_issue_comments(
    comments: Sequence[Mapping[str, Any]], *, pr_number: int | None = None
) -> list[IndependentHeadReview]:
    rows: list[IndependentHeadReview] = []
    for item in comments:
        body = str(item.get("body") or "")
        kwargs = {
            "created_at": str(item.get("created_at") or ""),
            "html_url": str(item.get("html_url") or ""),
            "reviewer_login": comment_author_login(item),
        }
        parsed = parse_independent_review_comment(body, **kwargs)
        if parsed is None:
            parsed = parse_staff_result_comment(body, pr_number=pr_number, **kwargs)
        if parsed is not None:
            rows.append(parsed)
    return rows


def parse_github_reviews(reviews: Sequence[Mapping[str, Any]]) -> list[IndependentHeadReview]:
    """Verdict rows from GitHub PR review objects (the REST ``/pulls/{pr}/reviews`` shape).

    Mirrors the live ``shared_scripts`` parser (#4884): a CHANGES_REQUESTED submission is
    a formal objection bound to its commit whatever its body says; an APPROVED from a
    fleet reviewer App bot counts even when its body carries no parseable marker, the way
    the merge shepherd counts it (AD#5933 replay). Other states contribute marker verdicts
    only. The sync bundle carries no trust gate here; RM's port keeps its own.
    """
    rows: list[IndependentHeadReview] = []
    for item in reviews:
        if not isinstance(item, Mapping):
            continue
        state = str(item.get("state") or "").strip().upper()
        body = str(item.get("body") or "")
        created_at = str(item.get("submitted_at") or "")
        html_url = str(item.get("html_url") or "")
        head_sha = str(item.get("commit_id") or "").strip()
        login = comment_author_login(item)
        kwargs = {"created_at": created_at, "html_url": html_url, "reviewer_login": login}
        if state == "CHANGES_REQUESTED":
            if not head_sha:
                continue
            model_match = _REVIEWER_MODEL.search(body)
            reviewer_model = _matched_reviewer_model(model_match) or login
            rows.append(
                IndependentHeadReview(
                    verdict="FIX-NEEDED",
                    head_sha=head_sha,
                    reviewer_model=reviewer_model,
                    **kwargs,
                )
            )
            continue
        if state not in {"COMMENTED", "APPROVED"} or not head_sha:
            continue
        if not reviewer_login_family(login) and login.lower() != _HUB_RELAY_LOGIN:
            # Only an authenticated fleet App publishes a verdict (#4885), as in the live copy.
            continue
        # A plain APPROVED state is not evidence: only the explicit marker verdict pinned
        # to a commit binds, the same rule the merge shepherd applies (#4885).
        parsed = parse_independent_review_comment(body, **kwargs)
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


def latest_independent_verdict_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
) -> tuple[str | None, str]:
    """Return the governing eligible verdict at ``head_sha``, or (None, detail) when absent.

    Post: a standing objection outranks a later PASS at the same head (#4778 parity —
    arrival order alone let one shallow PASS erase a detailed veto, which is how UD#16059
    merged); only a push that moves the head answers it in this trimmed port.
    """
    eligible = [
        row for row in reviews if verdict_is_independent(row, author_model) and head_sha_matches(row.head_sha, head_sha)
    ]
    if not eligible:
        return None, "no_independent_verdict_at_head"
    vetoes = [row for row in eligible if row.verdict in VETO_VERDICTS]
    if vetoes:
        first = min(vetoes, key=lambda row: row.created_at or "")
        return first.verdict, first.verdict
    latest = max(eligible, key=lambda row: row.created_at or "")
    return latest.verdict, latest.verdict


def independent_review_hold_reason(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    labels: Sequence[str] = (),
    unreadable: bool = False,
) -> list[str]:
    """Signal 5: independent exact-head verdicts at the current head gate arm and merge."""
    if unreadable:
        return ["independent exact-head review state is unreadable"]
    if not head_sha:
        return ["PR head SHA is unknown; independent exact-head review cannot be verified"]
    if not independent_review_gate_active(reviews, author_model=author_model, labels=labels):
        return []
    if not author_model:
        fix_at_head = [
            row
            for row in reviews
            if row.verdict in VETO_VERDICTS and row.reviewer_model and head_sha_matches(row.head_sha, head_sha)
        ]
        if fix_at_head:
            return [f"independent exact-head review is {fix_at_head[0].verdict} at {head_sha}"]
        return ["independent exact-head verdict at current head cannot be verified (author model unknown)"]
    verdict, detail = latest_independent_verdict_at_head(reviews, head_sha=head_sha, author_model=author_model)
    if verdict in VETO_VERDICTS:
        return [f"independent exact-head review is {verdict} at {head_sha}"]
    if verdict == ACCEPT_VERDICT:
        return []
    return [f"no independent exact-head verdict at current head ({detail})"]
