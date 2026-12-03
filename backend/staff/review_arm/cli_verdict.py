"""Publish a direct-CLI independent-review verdict. Never arms (RM #3143).

Hub-dispatched code-reviewer runs already publish through
``finalize_code_reviewer_run``. A desk CLI that is not one of those runs has
no HTTP intake. This module is that intake: it binds the ``STAFF_RESULT`` line
to the live pull-request head and publishes through the existing verdict
writer. It has no arm capability.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from dashboard_config import ORG
from staff.independent_exact_head_verdict import (
    parse_independent_exact_head_staff_result,
    validate_independent_verdict_against_run,
)
from staff.review import PROVIDER_FAMILY, canonical_author_provider

_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9._:+-]{1,80}$")

FetchHead = Callable[[str, int], str]
AuthorProvider = Callable[[str, int], str | None]
PublishVerdict = Callable[..., None]


@dataclass(frozen=True)
class CliVerdictReceipt:
    """Postcondition of a published direct-CLI verdict. ``armed`` is always false."""

    verdict: str
    pr_number: int
    head_sha: str
    repo: str

    @property
    def armed(self) -> bool:
        return False


def _repository_slug(repo: str) -> str:
    raw = str(repo or "").strip()
    if not raw:
        raise ValueError("repository is required")
    owner, separator, name = raw.partition("/")
    slug = name if separator else owner
    if separator and owner != ORG:
        raise ValueError("repository outside configured organization scope")
    if slug in {".", ".."} or not _SLUG_RE.fullmatch(slug):
        raise ValueError("repository slug is invalid")
    return slug


def _provider_family(provider: str | None) -> str:
    """``PROVIDER_FAMILY`` of a provider id, or ``""`` when it names none."""
    return PROVIDER_FAMILY.get(canonical_author_provider(str(provider or "").strip().lower()), "")


def accept_direct_cli_verdict(
    *,
    repo: str,
    result_line: str,
    reviewer_model: str,
    reviewer_provider: str,
    author_provider: AuthorProvider,
    fetch_head: FetchHead,
    publish: PublishVerdict,
) -> CliVerdictReceipt:
    """Publish one direct-CLI verdict bound to the live head.

    Preconditions: ``repo`` is this org's slug, ``reviewer_model`` is one token,
    and ``result_line`` contains ``STAFF_RESULT: independent_review PASS|FIX-NEEDED #N @sha``.
    ``reviewer_provider`` comes from the authenticated principal, never the body.
    Its family must be known and differ from ``author_provider``'s family for
    the PR, or ``PermissionError`` is raised before ``fetch_head``: the hub login
    carries no family, so a same-family PASS would launder a self-review.
    The live head from ``fetch_head`` must match that sha. Invalid inputs raise
    ``ValueError`` before ``fetch_head`` or ``publish``. A head mismatch raises
    ``VerdictContextMismatch`` and does not publish.

    Postcondition: ``publish`` was called once with the live head and
    ``seat="direct-cli"``. The receipt's ``armed`` property is false.
    """
    slug = _repository_slug(repo)
    model = str(reviewer_model or "").strip()
    if not _MODEL_RE.fullmatch(model):
        raise ValueError("reviewer_model is required and must be a single token")
    if "STAFF_RESULT:" not in str(result_line or ""):
        raise ValueError("result must include a STAFF_RESULT independent_review line")
    parsed = parse_independent_exact_head_staff_result(result_line)
    if parsed is None or parsed.pr_number <= 0:
        raise ValueError("result must include a STAFF_RESULT independent_review line")
    reviewer_family = _provider_family(reviewer_provider)
    if not reviewer_family:
        raise PermissionError("caller principal names no known reviewer provider")
    author_family = _provider_family(author_provider(slug, parsed.pr_number))
    if not author_family or author_family == reviewer_family:
        raise PermissionError("reviewer is not provably independent of the PR author's provider family")
    live = str(fetch_head(slug, parsed.pr_number) or "").strip().lower()
    validate_independent_verdict_against_run(
        parsed,
        expected_pr_number=parsed.pr_number,
        expected_head_sha=live,
    )
    publish(
        repo=slug,
        pr_number=parsed.pr_number,
        verdict=parsed.verdict,
        head_sha=live,
        reviewer_model=model,
        seat="direct-cli",
    )
    receipt = CliVerdictReceipt(
        verdict=parsed.verdict,
        pr_number=parsed.pr_number,
        head_sha=live,
        repo=slug,
    )
    if receipt.armed or receipt.head_sha != live or receipt.verdict != parsed.verdict:
        raise RuntimeError("direct-CLI verdict receipt violated its postcondition")
    return receipt


def receipt_payload(receipt: CliVerdictReceipt) -> dict[str, Any]:
    """JSON body for the intake route. Includes ``armed: false`` as an invariant."""
    return {
        "verdict": receipt.verdict,
        "pr_number": receipt.pr_number,
        "head_sha": receipt.head_sha,
        "repo": receipt.repo,
        "armed": receipt.armed,
    }
