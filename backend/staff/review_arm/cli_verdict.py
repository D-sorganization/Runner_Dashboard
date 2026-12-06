"""HTTP intake for a desk-CLI ``STAFF_RESULT`` verdict, bound to the live PR head. Never arms (RM #3143)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from dashboard_config import ORG
from staff.independent_exact_head_verdict import (
    parse_independent_exact_head_staff_result,
    validate_independent_verdict_against_run,
)
from staff.review import PROVIDER_FAMILY, SHARED_FLEET_PROVIDER, canonical_author_provider

_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9._:+-]{1,80}$")

FetchHead = Callable[[str, int], str]
AuthorProviders = Callable[[str, int], frozenset[str]]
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
    author_providers: AuthorProviders,
    fetch_head: FetchHead,
    publish: PublishVerdict,
) -> CliVerdictReceipt:
    """Publish one direct-CLI verdict bound to the live head.

    Pre: ``repo`` is this org's slug, ``reviewer_model`` one token, ``result_line`` holds
    ``STAFF_RESULT: independent_review PASS|FIX-NEEDED #N @sha`` (else ``ValueError``).
    ``reviewer_provider`` is the authenticated principal's, never the body's; its family must
    be known, absent from ``author_providers`` (all PR provenance, read between two live heads)
    and the PR must carry no ``SHARED_FLEET_PROVIDER`` login — every CLI lane can push under that
    one App account, so a family comparison cannot prove independence on it. Either case raises
    ``PermissionError``: the hub login has no family, so a same-family PASS launders a self-review.
    A live head other than ``@sha``, before or after, raises ``VerdictContextMismatch``.
    Post: ``publish`` ran once with the live head and ``seat="direct-cli"``; never armed.
    """
    slug = _repository_slug(repo)
    model = str(reviewer_model or "").strip()
    if not _MODEL_RE.fullmatch(model):
        raise ValueError("reviewer_model is required and must be a single token")
    has_line = "STAFF_RESULT:" in str(result_line or "")
    parsed = parse_independent_exact_head_staff_result(result_line) if has_line else None
    if parsed is None or parsed.pr_number <= 0:
        raise ValueError("result must include a STAFF_RESULT independent_review line")
    reviewer_family = _provider_family(reviewer_provider)
    if not reviewer_family:
        raise PermissionError("caller principal names no known reviewer provider")
    live = ""
    for _read in ("before", "after"):  # provenance is read between two equal live heads
        head = str(fetch_head(slug, parsed.pr_number) or "").strip().lower()
        validate_independent_verdict_against_run(parsed, expected_pr_number=parsed.pr_number, expected_head_sha=head)
        if not live:
            live = head
            provenance = author_providers(slug, parsed.pr_number)
            if SHARED_FLEET_PROVIDER in provenance:
                raise PermissionError("shared fleet App login authored the PR, so independence is unprovable")
            author_families = {_provider_family(p) for p in provenance} - {""}
            if not author_families or reviewer_family in author_families:
                raise PermissionError("reviewer is not provably independent of the PR author's provider family")
    publish(
        repo=slug,
        pr_number=parsed.pr_number,
        verdict=parsed.verdict,
        head_sha=live,
        reviewer_model=model,
        seat="direct-cli",
    )
    receipt = CliVerdictReceipt(verdict=parsed.verdict, pr_number=parsed.pr_number, head_sha=live, repo=slug)
    if receipt.armed or receipt.head_sha != live or receipt.verdict != parsed.verdict:
        raise RuntimeError("direct-CLI verdict receipt violated its postcondition")
    return receipt


def receipt_payload(receipt: CliVerdictReceipt) -> dict[str, Any]:
    """JSON body for the intake route. Includes ``armed: false`` as an invariant."""
    return {**asdict(receipt), "armed": receipt.armed}
