"""Post a review-arm relay as the Runner Dashboard GitHub App (RM #3140, RD #4836)."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

import httpx
from coordination.merge_shepherd_exact_head import head_sha_matches
from dashboard_config import ORG
from head_sha import head_sha_or_empty
from staff.independent_exact_head_verdict import (
    READ_BACK_ATTEMPTS,
    READ_BACK_DELAY_SECONDS,
    VerdictPostError,
    build_independent_verdict_comment_body,
    mint_runner_dashboard_verdict_token,
    parse_bound_marker,
    post_pr_comment,
)
from staff.review_arm.hub_port import COMMENT_LIMIT
from staff.review_arm.verdicts import RunOutcome
from staff.staff_github_pr_review import RUNNER_DASHBOARD_BOT_LOGIN

RELAY_SEAT = "review-arm"
_APP_USER_DENIED = "resource not accessible by integration"


class RelayPublishError(RuntimeError):
    """Raised instead of posting when the relay cannot be certified."""


def mint_app_token(repo: str) -> str:
    return mint_runner_dashboard_verdict_token(repo).token


def probe_github_user(token: str) -> tuple[int, Any]:
    try:
        resp = httpx.get(
            "https://api.github.com/user",
            headers=_headers(token),
            timeout=httpx.Timeout(30.0),
        )
    except httpx.HTTPError as exc:
        raise RelayPublishError(f"refusing to post: GET /user failed: {exc}") from exc
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    return resp.status_code, payload


def identity_probe_defect(status: int, payload: Any) -> str:
    """Empty when the token is a GitHub App integration. Any user login refuses the write."""
    message = str(payload.get("message") or "") if isinstance(payload, Mapping) else ""
    if status == 403 and _APP_USER_DENIED in message.lower():
        return ""
    if status == 200:
        login = str(payload.get("login") or "user") if isinstance(payload, Mapping) else "user"
        return f"refusing to post as personal account {login} before write"
    detail = message or "unreadable"
    return f"refusing to post: GET /user returned HTTP {status} ({detail})"


def post_relay_comment(repo: str, pr: int, body: str, token: str) -> int:
    try:
        return post_pr_comment(full_repo=f"{ORG}/{repo}", pr_number=pr, body=body, token=token)
    except VerdictPostError as exc:
        raise RelayPublishError(str(exc)) from exc


def read_stored_comment(repo: str, comment_id: int, token: str) -> Mapping[str, Any]:
    """Read the comment GitHub stored, with the same App token that posted it."""
    url = f"https://api.github.com/repos/{ORG}/{repo}/issues/comments/{int(comment_id)}"
    try:
        resp = httpx.get(url, headers=_headers(token), timeout=httpx.Timeout(30.0))
    except httpx.HTTPError as exc:
        raise RelayPublishError(f"stored relay read-back failed: {exc}") from exc
    if resp.status_code >= 400:
        raise RelayPublishError(f"stored relay read-back refused: HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise RelayPublishError("stored relay read-back was not JSON") from exc
    if not isinstance(payload, Mapping):
        raise RelayPublishError("stored relay read-back was not an object")
    return payload


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _approve_binding(outcome: RunOutcome, head: str, reviewer_model: str) -> tuple[str, str, str] | None:
    """The triple an approve relay must store, or None when this run earns no marker."""
    if outcome.kind != "verdict" or outcome.verdict != "approve":
        return None
    full = head_sha_or_empty(head)
    pin = head_sha_or_empty(outcome.verdict_head)
    model = (reviewer_model or "").strip()
    if not pin or not full.startswith(pin) or not model:
        return None
    return (model, "PASS", full)


def compose_relay_body(
    *,
    run_id: str,
    head: str,
    text: str,
    outcome: RunOutcome,
    reviewer_model: str,
) -> tuple[str, tuple[str, str, str] | None]:
    """Verbatim findings, then one marker whose model, verdict, and head are a single block."""
    prose = f"Exact-head review relay ({run_id}) at `{head[:8]}`; the reviewer's final output verbatim:\n\n{text}"
    binding = _approve_binding(outcome, head, reviewer_model)
    if binding is None:
        return prose[:COMMENT_LIMIT], None
    model, verdict, full = binding
    marker = build_independent_verdict_comment_body(
        verdict=verdict,
        head_sha=full,
        reviewer_model=model,
        seat=RELAY_SEAT,
    )
    kept = prose[: max(0, COMMENT_LIMIT - len(marker) - 2)]
    return f"{kept}\n\n{marker}", binding


def binding_defect(body: str, *, reviewer_model: str, verdict: str, head: str) -> str:
    bound = parse_bound_marker(body)
    if bound is None:
        return "comment does not bind model, verdict, and head together"
    model, got, sha = bound
    if model.casefold() != reviewer_model.strip().casefold():
        return f"bound model {model} is not recorded reviewer {reviewer_model}"
    if got != verdict:
        return f"bound verdict {got} is not {verdict}"
    if not head_sha_matches(sha, head):
        return f"bound head {sha} is not {head}"
    return ""


def stored_result_defect(
    stored: Mapping[str, Any],
    *,
    reviewer_model: str,
    verdict: str,
    head: str,
    require_binding: bool,
) -> str:
    user = stored.get("user")
    login = str(user.get("login") or "") if isinstance(user, Mapping) else ""
    kind = str(user.get("type") or "") if isinstance(user, Mapping) else ""
    if login.casefold() != RUNNER_DASHBOARD_BOT_LOGIN.casefold() or kind.casefold() != "bot":
        shown = login or "unknown"
        return f"stored comment is {shown} ({kind or 'untyped'}), not {RUNNER_DASHBOARD_BOT_LOGIN}"
    if not require_binding:
        return ""
    return binding_defect(str(stored.get("body") or ""), reviewer_model=reviewer_model, verdict=verdict, head=head)


def publish_review_relay(
    *,
    repo: str,
    pr: int,
    head: str,
    run_id: str,
    text: str,
    outcome: RunOutcome,
    reviewer_model: str,
) -> None:
    """Post one relay, or raise before the write when the signer is not the App."""
    body, binding = compose_relay_body(
        run_id=run_id, head=head, text=text, outcome=outcome, reviewer_model=reviewer_model
    )
    if binding is not None:
        defect = binding_defect(body, reviewer_model=binding[0], verdict=binding[1], head=binding[2])
        if defect:
            raise RelayPublishError(defect)
    try:
        token = mint_app_token(repo)
    except VerdictPostError as exc:
        raise RelayPublishError(str(exc)) from exc
    status, payload = probe_github_user(token)
    defect = identity_probe_defect(status, payload)
    if defect:
        raise RelayPublishError(defect)
    comment_id = post_relay_comment(repo, pr, body, token)
    model, verdict = (binding[0], binding[1]) if binding is not None else ("", "")
    last = "stored relay could not be read back"
    for attempt in range(READ_BACK_ATTEMPTS):
        if attempt:
            time.sleep(READ_BACK_DELAY_SECONDS)
        try:
            stored = read_stored_comment(repo, comment_id, token)
        except RelayPublishError as exc:
            last = str(exc)
            continue
        defect = stored_result_defect(
            stored,
            reviewer_model=model,
            verdict=verdict,
            head=head,
            require_binding=binding is not None,
        )
        if defect:
            raise RelayPublishError(defect)
        return
    raise RelayPublishError(last)
