"""Code Reviewer runtime: cross-provider selection, verdict parsing (WP-1.3, #1518)."""

from __future__ import annotations

import logging
import os
import re
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from head_sha import STAFF_GRANT, VETO_PIN, is_canonical_head_sha
from staff.verification import GhCliPrProbe

log = logging.getLogger("dashboard.staff.review")

DEFAULT_REVIEW_FOCUS = "code review"
# Primary reviewers Codex (gpt-6.1-sol), Gemini 4 Neon (antigravity), Claude Opus 5.5; Grok 4.7
# through cursor-agent is backup-only, so it stays last (#4888). Mirrors the code-reviewer chain
# in config/staff_role_provider_chains.json, which carries the per-role models.
DEFAULT_REVIEWER_PROVIDERS: tuple[str, ...] = ("antigravity", "claude", "codex", "cursor-agent")
# Defect-only review policy carried in every dispatched review prompt (#4888, th_eec9aa9e4b40).
DEFECT_ONLY_REVIEW_POLICY = (
    "Defect-only review: report bugs, not preferences. "
    "Block (verdict changes) only on High-severity bugs, or on Medium-severity bugs in "
    "security, auth, CI, merge gates, physics, conservation laws or migrations. "
    "Never raise style, naming, formatting or wording nits; leave them out entirely. "
    "Every blocking finding must cite file:line evidence from the diff and a concrete "
    "failure scenario (inputs or state that lead to the wrong result or crash); a finding "
    "without both is dropped. With no blocking finding, approve."
)


@dataclass(frozen=True)
class Finding:
    """One structured review finding; ``severity`` is the P0-P3 scale."""

    severity: str
    summary: str = ""
    file: str = ""
    line: int | None = None


_VERDICT_ALIASES: dict[str, str] = {
    "APPROVE": "APPROVE",
    "APPROVED": "APPROVE",
    "PASS": "APPROVE",
    "COMMENT": "COMMENT",
    "REQUEST_CHANGES": "REQUEST_CHANGES",
    "REQUEST-CHANGES": "REQUEST_CHANGES",
    "CHANGES_REQUESTED": "REQUEST_CHANGES",
    "CHANGES-REQUESTED": "REQUEST_CHANGES",
    "REJECT": "REQUEST_CHANGES",
    "REJECTED": "REQUEST_CHANGES",
    "FAIL": "REQUEST_CHANGES",
}
_BLOCKING_SEVERITIES = frozenset({"P0", "P1"})


def normalize_defect_only_verdict(raw_verdict: str, findings: Iterable[Finding] = ()) -> str:
    """Normalize a model verdict, failing closed on a contradiction (#4888).

    Post: ``APPROVE``/``COMMENT``/``REQUEST_CHANGES``. An APPROVE carrying an
    unresolved P0/P1 finding becomes REQUEST_CHANGES
    (``verdict_finding_contradiction``), and an unknown token never earns
    approval credit.
    """
    token = (raw_verdict or "").strip().upper().replace(" ", "_")
    verdict = _VERDICT_ALIASES.get(token, "REQUEST_CHANGES")
    if verdict == "APPROVE" and any(f.severity.strip().upper() in _BLOCKING_SEVERITIES for f in findings):
        return "REQUEST_CHANGES"
    return verdict


@dataclass(frozen=True)
class ReviewPrompt:
    """Cache-aware split: static instructions vs volatile PR metadata (#5097)."""

    system: str
    user: str

    def render(self) -> str:
        return f"{self.system}\n\n{self.user}"


def _bind_head_sha(head_sha: str) -> str:
    """Canonical exact-head binding for a review prompt (#4888, #4251).

    Pre: ``head_sha`` is a hex SHA or unique short prefix (7-64 chars).
    Post: the stripped, lowercased SHA; anything else (empty, a branch
    name, non-hex, over-long) raises ``ValueError`` so a verdict can
    never be rendered against an unbound or moved revision.
    """
    normalized = (head_sha or "").strip().lower()
    if not is_canonical_head_sha(normalized):
        raise ValueError("head_sha must be a 7-64 character hex SHA bound at dispatch time")
    return normalized


def _review_user(*, pr: int, repo: str, head_sha: str, diff: str, file_paths: Iterable[str]) -> str:
    bound_sha = _bind_head_sha(head_sha)
    files = "\n".join(f"- {path}" for path in file_paths) or "- (diff only)"
    return f"PR #{pr} in {repo}\nhead_sha: {bound_sha}\nchanged files:\n{files}\n\ndiff:\n{diff}"


def build_review_prompt(
    *,
    pr: int,
    repo: str,
    head_sha: str,
    diff: str,
    file_paths: Iterable[str] = (),
    focus: str = DEFAULT_REVIEW_FOCUS,
) -> ReviewPrompt:
    """Defect-only first-pass prompt; all PR metadata stays out of the static prefix."""
    system = (
        f"{DEFECT_ONLY_REVIEW_POLICY}\n\n"
        f"You are the {REVIEWER_ROLE}. Focus: {focus}. "
        "Cite file:line evidence from the diff for every blocking finding."
    )
    return ReviewPrompt(system, _review_user(pr=pr, repo=repo, head_sha=head_sha, diff=diff, file_paths=file_paths))


def build_exact_head_review_prompt(
    *,
    pr: int,
    repo: str,
    head_sha: str,
    diff: str,
    file_paths: Iterable[str] = (),
    focus: str = DEFAULT_REVIEW_FOCUS,
) -> ReviewPrompt:
    """Exact-head prompt: judge only ``head_sha``, never a moved revision (#4251)."""
    system = (
        f"{DEFECT_ONLY_REVIEW_POLICY}\n\n"
        f"You are the {REVIEWER_ROLE} doing an exact-head pass. Judge only the head_sha in the user "
        f"message; ignore any other revision. Focus: {focus}. "
        "Cite file:line evidence from the diff for every blocking finding."
    )
    return ReviewPrompt(system, _review_user(pr=pr, repo=repo, head_sha=head_sha, diff=diff, file_paths=file_paths))


def build_re_review_prompt(
    *,
    pr: int,
    repo: str,
    head_sha: str,
    diff: str,
    file_paths: Iterable[str] = (),
    prior_findings: Iterable[Finding] = (),
    focus: str = DEFAULT_REVIEW_FOCUS,
) -> ReviewPrompt:
    """Re-review after a fix: resolve every prior finding at the new head."""
    prior = "\n".join(f"- {f.severity}: {f.summary}" for f in prior_findings) or "- none"
    system = (
        f"{DEFECT_ONLY_REVIEW_POLICY}\n\n"
        f"You are the {REVIEWER_ROLE} re-reviewing after a fix. Resolve each prior finding at the "
        f"head_sha in the user message. Focus: {focus}.\nPrior findings:\n{prior}"
    )
    return ReviewPrompt(system, _review_user(pr=pr, repo=repo, head_sha=head_sha, diff=diff, file_paths=file_paths))


REVIEWER_ROLE = "code-reviewer"
AUTO_REVIEW_REQUESTER = "staff:auto-review"
# Carried in the review prompt so the runner, which only sees the run record, knows the
# verdict came from the author's own provider family (#1579).
SAME_PROVIDER_TAG = "[review:same-provider]"
# How many recent runs the author and dedup lookups scan.
RUN_LOOKUP_LIMIT = 200

PROVIDER_FAMILY: dict[str, str] = {
    "claude": "anthropic",
    "claude-ollama": "anthropic",
    "anthropic-api": "anthropic",
    "codex": "openai",
    "gemini": "google",
    "antigravity": "google",
    "cursor-agent": "cursor",
    "ollama": "local",
    "qwen": "alibaba",
    "grok": "xai",
    "grok-chat": "xai",  # legacy author ids on pre-registry runs
}

# ``_login_provider``'s answer for ``d-sorggeneralagent[bot]``: one App account that several CLI
# lanes push under, so it names no single vendor family. It is deliberately absent from
# ``PROVIDER_FAMILY`` and still counts as PR provenance: its presence means the author's family
# cannot be attributed, which fails closed instead of laundering a self-review (#4900).
SHARED_FLEET_PROVIDER = "fleet"

# Alternates must be CLI-accepted ids or aliases; a provider without an entry reviews on its default model.
ALTERNATE_MODELS: dict[str, str] = {
    "claude": "haiku",
    "antigravity": "gemini-3.8-flash-medium",
}

#: Reviewer preference by risk tier: Opus [anthropic], Codex [openai], Neon [google], then the
#: multi-vendor cursor-agent router as backup only (#4888).
_REVIEWER_PREFERENCE: tuple[str, ...] = ("claude", "codex", "antigravity", "cursor-agent")
_GOOGLE_FAMILY_PROVIDERS = frozenset({"antigravity", "gemini", "neon"})
_MODEL_FAMILY_HINTS: tuple[tuple[str, str], ...] = (
    ("claude", "anthropic"),
    ("opus", "anthropic"),
    ("haiku", "anthropic"),
    ("sonnet", "anthropic"),
    ("gpt", "openai"),
    ("codex", "openai"),
    ("o3", "openai"),
    ("o4", "openai"),
    ("gemini", "google"),
    ("neon", "google"),
    ("grok", "xai"),
    ("qwen", "alibaba"),
)


class RiskRequirement(Protocol):
    """Structural view of ``playbook.RiskAssessment`` (avoids a review<->playbook cycle)."""

    required_families: int


def _resolved_family(provider: str, model: str = "") -> str:
    """Vendor family for a provider, resolving a multi-vendor router by its model slug (#5100)."""
    family = PROVIDER_FAMILY.get(provider, provider)
    if provider == "cursor-agent" or model:
        lowered = (model or "").casefold()
        for hint, hinted in _MODEL_FAMILY_HINTS:
            if hint in lowered:
                return hinted
    return family


@dataclass(frozen=True)
class ReviewerSelection:
    """Reviewer routing result: providers, their explicit models and any fallback flag."""

    providers: tuple[str, ...] = ()
    models: Mapping[str, str] = field(default_factory=dict)
    same_provider: bool = False
    fallback_mode: str = ""
    action: str = "dispatch"
    reason: str = ""


def select_reviewers_for_risk_tier(
    *,
    repo: str,
    author_provider: str,
    author_model: str = "",
    risk_req: RiskRequirement | int,
    cooling_providers: Iterable[str] = (),
    has_scope: bool = False,
    allow_same_provider_fallback_standard: bool = True,
) -> ReviewerSelection:
    """Route independent reviewer families for this risk tier (#4888).

    Pre: ``risk_req`` exposes ``required_families`` or is that int.
    Post: picks ``required_families`` distinct non-author vendor families in
    preference order (Opus, Codex, Neon). Gemini/antigravity is dropped for a
    restricted repo (#4894), cursor-agent only with an explicit PR/issue scope and
    always with a model slug (#5106/#5100). When no independent family remains, a
    high-risk request fails closed (``cooldown_hold``/``hold_for_independent_family``);
    a standard one may take the #5020 same-provider Haiku alternate only when allowed.
    """
    from staff.role_provider_chains import is_antigravity_restricted_repo, role_provider_model

    required = max(1, risk_req) if isinstance(risk_req, int) else max(1, int(risk_req.required_families))
    restricted = is_antigravity_restricted_repo(repo)
    cooling = {p.strip().casefold() for p in cooling_providers if p}
    author_family = _resolved_family(author_provider, author_model)

    def model_for(provider: str) -> str:
        return role_provider_model(REVIEWER_ROLE, provider) or ""

    usable: list[tuple[str, str, str]] = []
    seen_families: set[str] = set()
    cooled_out = False
    for provider in _REVIEWER_PREFERENCE:
        model = model_for(provider)
        family = _resolved_family(provider, model)
        if restricted and (provider in _GOOGLE_FAMILY_PROVIDERS or family == "google"):
            continue
        if provider == "cursor-agent" and not has_scope:
            continue
        if provider in cooling or family in cooling:
            cooled_out = True
            continue
        if family == author_family or family in seen_families:
            continue
        seen_families.add(family)
        usable.append((provider, family, model))

    if len(usable) >= required:
        chosen = usable[:required]
        return ReviewerSelection(
            providers=tuple(p for p, _, _ in chosen),
            models={p: m for p, _, m in chosen if m},
            reason="independent_families",
        )

    if required >= 2:
        reason = "cooldown_hold" if cooled_out else "hold_for_independent_family"
        return ReviewerSelection(action=reason, reason=reason)

    if allow_same_provider_fallback_standard:
        for provider in _REVIEWER_PREFERENCE:
            family = _resolved_family(provider, model_for(provider))
            if family != author_family or provider in cooling or family in cooling:
                continue
            if restricted and (provider in _GOOGLE_FAMILY_PROVIDERS or family == "google"):
                continue
            if provider == "cursor-agent" and not has_scope:
                continue
            alternate = ALTERNATE_MODELS.get(provider)
            if alternate:
                mode = "same_provider_haiku" if alternate == "haiku" else "same_provider_alternate"
                return ReviewerSelection(
                    providers=(provider,),
                    models={provider: alternate},
                    same_provider=True,
                    fallback_mode=mode,
                    reason="no_independent_family",
                )
    reason = "cooldown_hold" if cooled_out else "hold_for_independent_family"
    return ReviewerSelection(action=reason, reason=reason)


# GitHub App logins that authenticate exactly one provider (#4764). Antigravity Desktop opens
# PRs as d-sorggeminiagent[bot] with no run-store record and no Agent-Id trailer, so the login is
# the only provenance available to review-arm. Kept narrower on purpose than the login regex in
# coordination.merge_shepherd_exact_head._login_provider: d-sorgcodexagent[bot] is shared by the
# Codex and Qwen CLI lanes, and d-sorggeneralagent[bot] is the shared fleet bot, so both (plus any
# human or external login) stay unresolved and keep escalating unknown_author (fail-closed).
_UNAMBIGUOUS_AUTHOR_LOGINS: dict[str, str] = {
    "d-sorggeminiagent[bot]": "antigravity",
    "d-sorgagyagent[bot]": "antigravity",
    "d-sorgclaudeagent[bot]": "claude",
}


def provider_from_author_login(login: str) -> str | None:
    """Provider id when ``login`` names exactly one provider; None when it is shared or unknown."""
    return _UNAMBIGUOUS_AUTHOR_LOGINS.get((login or "").strip().lower())


# Used only until the priority file has been loaded.
FALLBACK_P0_P1_REPOS: frozenset[str] = frozenset(
    {
        "Gasification_Model",
        "Runner_Dashboard",
        "Tools",
        "UpstreamDrift",
        "AffineDrift",
        "Repository_Management",
        "Tools_Private",
    }
)


def review_scope_repos() -> frozenset[str]:
    """Return the set of repos in review scope (P0 and P1).

    Uses cached priority tiers from projects.service when available, falling back to
    FALLBACK_P0_P1_REPOS until the priority file has been loaded.
    """
    from projects.service import cached_repos_in_tiers

    return cached_repos_in_tiers(("P0", "P1")) or FALLBACK_P0_P1_REPOS


FORBIDDEN_REVIEW_KEYS: frozenset[str] = frozenset(
    {
        "request_changes",
        "event",
        "blocking",
        "enforce",
    }
)

_VERDICT_RE = re.compile(
    rf"STAFF_RESULT:\s*review\s+(approve{STAFF_GRANT}|changes|escalate)\s+#(\d+)(?:\s+@({VETO_PIN}))?(?!\d|\s+@)",
    re.IGNORECASE,
)

_TRAILER_RE = re.compile(
    r"Agent-Id:\s*([a-zA-Z0-9_-]+)",
    re.IGNORECASE,
)


class CommitTrailerProbe(Protocol):
    def get_commit_messages(self, repo: str, pr_number: int) -> list[str]: ...

    def get_pull_head_sha(self, repo: str, pr_number: int) -> str: ...


class GhCliCommitProbe(GhCliPrProbe):
    """Reads a PR's commit messages with one scoped ``gh api`` REST call.

    Reuses ``GhCliPrProbe``'s CLI plumbing, so it works from the runner's plain threads.
    """

    def get_commit_messages(self, repo: str, pr_number: int) -> list[str]:
        full = repo if "/" in repo else f"{self.org}/{repo}"
        commits = self._api(f"/repos/{full}/pulls/{int(pr_number)}/commits?per_page=100") or []
        return [str((c.get("commit") or {}).get("message") or "") for c in commits]

    def get_pull_provenance(self, repo: str, pr_number: int) -> tuple[list[str], list[str]]:
        """(every commit message, every login on the PR): the opener plus each commit's author and committer."""
        full = repo if "/" in repo else f"{self.org}/{repo}"
        commits = self._api(f"/repos/{full}/pulls/{int(pr_number)}/commits?per_page=100") or []
        opener = str(((self._api(f"/repos/{full}/pulls/{int(pr_number)}") or {}).get("user") or {}).get("login") or "")
        logins = [str((c.get(k) or {}).get("login") or "") for c in commits for k in ("author", "committer")]
        return [str((c.get("commit") or {}).get("message") or "") for c in commits], [opener, *logins]

    def get_pull_head_sha(self, repo: str, pr_number: int) -> str:
        full = repo if "/" in repo else f"{self.org}/{repo}"
        pr = self._api(f"/repos/{full}/pulls/{int(pr_number)}")
        sha = str((pr.get("head") or {}).get("sha") or "").strip().lower()
        if not sha:
            raise ValueError(f"PR #{pr_number} on {repo} has no head SHA")
        return sha


@dataclass(frozen=True)
class ReviewSelection:
    provider: str
    model: str | None = None
    same_provider: bool = False


@dataclass(frozen=True)
class ReviewVerdict:
    verdict: str | None
    pr_number: int | None
    outcome: str
    status: str  # "succeeded" | "failed" | "needs_input"
    same_provider: bool = False
    head_sha: str = ""
    error: str | None = None


def select_reviewer_provider(
    author_provider: str | None,
    role_providers: list[str] | None = None,
    *,
    role_spec: Any = None,
    repo: str = "",
) -> ReviewSelection:
    """Pick the first provider in the role failover chain that is not the PR author.

    Walks ``retry.failover_chain`` order when ``role_spec`` is set, else ``role_providers``.
    If only the author's provider family remains, uses an alternate model and flags same-provider.
    Post: never returns ``antigravity`` for a repo where Gemini is restricted (#4888).
    """
    from staff.provider_failover_config import resolve_failover_chain
    from staff.role_provider_chains import (
        is_antigravity_restricted_repo,
        prioritize_reviewer_chain,
        prioritize_reviewer_providers,
    )

    chain: tuple[Any, ...] = ()
    healthy = list(role_providers or []) if role_providers else None
    if role_spec is not None:
        skip = frozenset({author_provider}) if author_provider else None
        chain = resolve_failover_chain(role_spec, skip_providers=skip, repo=repo)
        if healthy is not None:
            allowed = frozenset(healthy)
            chain = tuple(s for s in chain if s.provider in allowed)
        # #5085: never open a review on a provider that is in an active quota cooldown; a
        # usable independent reviewer (claude/antigravity) outranks codex.
        chain = prioritize_reviewer_chain(chain)
        providers = [s.provider for s in chain] or list(healthy or DEFAULT_REVIEWER_PROVIDERS)
    else:
        providers = list(healthy or DEFAULT_REVIEWER_PROVIDERS)
    if is_antigravity_restricted_repo(repo):
        # Filter the final list (fail closed): an empty healthy list must not fall back to defaults
        # that include antigravity. ``chain`` is already repo-filtered by resolve_failover_chain.
        providers = [p for p in providers if p != "antigravity"]
    providers = list(prioritize_reviewer_providers(tuple(providers)))
    if not providers:
        # Fall back to Claude but keep flowing through the tail so a Claude author is
        # still detected as same-provider and downgraded to the alternate model (#4888).
        providers = ["claude"]

    if not author_provider:
        head = chain[0] if role_spec is not None and chain else None
        model = head.model if head is not None else None
        return ReviewSelection(provider=providers[0], model=model, same_provider=False)

    author_family = PROVIDER_FAMILY.get(author_provider, author_provider)
    steps = chain if role_spec is not None else []
    if steps:
        for step in steps:
            p = step.provider
            p_family = PROVIDER_FAMILY.get(p, p)
            if p != author_provider and p_family != author_family:
                return ReviewSelection(provider=p, model=step.model, same_provider=False)
    for p in providers:
        p_family = PROVIDER_FAMILY.get(p, p)
        if p != author_provider and p_family != author_family:
            return ReviewSelection(provider=p, model=None, same_provider=False)

    fallback_provider = providers[0]
    alt_model = ALTERNATE_MODELS.get(fallback_provider)
    if role_spec is not None and steps:
        alt_model = steps[0].model or alt_model
    return ReviewSelection(provider=fallback_provider, model=alt_model, same_provider=True)


def canonical_author_provider(provider: str) -> str:
    """Collapse a lane-scoped Qwen or Grok id onto its ``PROVIDER_FAMILY`` key.

    Lanes record ``Agent-Id: qwen`` or ``Agent-Id: qwen-<lane>`` (RM #3107
    uses ``qwen-og-gm-rm``), and Grok CLI lanes name their model
    (``grok-4.7-high``, RD#4784). Review-arm escalates ``unknown_author``
    unless the token is a ``PROVIDER_FAMILY`` key. Other providers are unchanged.
    """
    token = provider.strip()
    lowered = token.lower()
    # #5140: agy lanes stamp Agent-Id: agy (antigravity is the family key) and
    # the Ollama Cloud qwen lane stamps ollama-cloud / qwen-ollama-cloud.
    if lowered == "agy":
        return "antigravity"
    if lowered == "ollama-cloud":
        return "qwen"
    if lowered == "qwen" or lowered.startswith(("qwen-", "qwen/")):
        return "qwen"
    if lowered == "grok" or lowered.startswith(("grok-", "grok/")):
        return "grok"
    return token


def detect_author_provider(
    repo: str,
    pr_number: int,
    branch: str = "",
    store: Any = None,
    gh_probe: Any = None,
    author_login: str = "",
) -> str | None:
    """Detect the provider that created the PR from the run store, trailers, author login or branch.

    ``RunStore.list_runs`` has no repo filter, so runs are filtered by repo here. Evidence is
    consulted strongest-first: a recorded run, then the author's own ``Agent-Id`` trailer, then a
    single-provider App login, then the lane branch prefix (#4764).
    """
    if store is not None:
        try:
            for r in store.list_runs(limit=RUN_LOOKUP_LIMIT):
                if getattr(r, "repo", "") != repo or getattr(r, "role", "") == REVIEWER_ROLE:
                    continue
                if getattr(r, "pr_number", None) == pr_number or (branch and getattr(r, "branch", "") == branch):
                    prov = getattr(r, "provider", None)
                    if prov:
                        return canonical_author_provider(str(prov))
        except Exception:
            log.warning("Failed to lookup run by PR #%s in repo %s", pr_number, repo, exc_info=True)

    if gh_probe is not None:
        try:
            messages = gh_probe.get_commit_messages(repo, pr_number)
            for msg in messages:
                m = _TRAILER_RE.search(msg)
                if m:
                    return canonical_author_provider(m.group(1).lower())
        except Exception:
            log.warning("Failed to inspect commit trailers for PR #%s in repo %s", pr_number, repo, exc_info=True)

    from_login = provider_from_author_login(author_login)
    if from_login:
        return from_login

    from staff.role_provider_chains import infer_author_provider_from_branch

    if branch:
        from_branch = infer_author_provider_from_branch(branch)
        if from_branch:
            return from_branch

    return None


def pull_provenance_providers(repo: str, pr_number: int, probe: Any) -> frozenset[str]:
    """Every ``PROVIDER_FAMILY`` provider on the PR, plus ``SHARED_FLEET_PROVIDER`` for the shared bot.

    Trailers and fleet App logins are read together: author-written text only adds providers, so a
    forged trailer cannot hide the lane's own login. Unresolvable logins (a human, ``web-flow``) name
    no provider and are dropped; the shared fleet bot is kept because callers must fail closed on it.
    Raises ``PermissionError`` when the history is too long to read whole.
    """
    from coordination.merge_shepherd_exact_head import _login_provider  # noqa: PLC0415

    messages, logins = probe.get_pull_provenance(repo, pr_number)
    if len(messages) >= 100:  # one REST page: refuse a longer history, never truncate it
        raise PermissionError("PR commit history is too long to prove reviewer independence")
    found = {canonical_author_provider(t.lower()) for m in messages for t in _TRAILER_RE.findall(m)}
    found |= {_login_provider(login) for login in logins}
    return frozenset(p for p in found if p in PROVIDER_FAMILY or p == SHARED_FLEET_PROVIDER)


def is_same_provider_review(prompt: str) -> bool:
    """Whether a review run's prompt carries the same-provider mark set at selection."""
    return SAME_PROVIDER_TAG in (prompt or "")


def provider_family_members(provider: str) -> frozenset[str]:
    """Every provider id sharing ``provider``'s vendor family, including itself."""
    family = PROVIDER_FAMILY.get(provider, provider)
    return frozenset({provider, *(pid for pid, fam in PROVIDER_FAMILY.items() if fam == family)})


def provider_matches_author_family(provider: str, author_provider: str | None) -> bool:
    """Whether ``provider`` is the author's provider or shares its vendor family."""
    if not author_provider:
        return False
    return PROVIDER_FAMILY.get(provider, provider) == PROVIDER_FAMILY.get(author_provider, author_provider)


def same_provider_at_completion(
    *,
    provider: str,
    repo: str,
    pr_number: int | None,
    branch: str = "",
    prompt: str = "",
) -> bool:
    """Recompute the same-provider flag from the attempt that actually completed.

    A mid-run failover can land on or off the PR author's family after
    ``SAME_PROVIDER_TAG`` was baked into the prompt at selection, so the completing
    attempt's provider is authoritative (#5051). Without author evidence the
    selection-time tag remains the only signal.
    """
    author = detect_author_provider(repo=repo, pr_number=int(pr_number or 0), branch=branch)
    if not author:
        return is_same_provider_review(prompt)
    return provider_matches_author_family(provider, author)


def parse_review_verdict(text: str, *, same_provider: bool = False) -> ReviewVerdict:
    """Parse a review verdict from STAFF_RESULT line.

    Valid: STAFF_RESULT: review approve|changes|escalate #<pr>
    Malformed: Line exists but fails to match contract -> status="failed"
    Missing: No STAFF_RESULT line -> status="needs_input"
    """
    # RunStore persists the normalized outcome, without the STAFF_RESULT prefix.
    normalized = re.fullmatch(
        r"review (approve|changes|escalate) #\d+(?: @[0-9a-fA-F]{7,40})?(?: \(same-provider\))?", text.strip()
    )
    if normalized:
        text = f"STAFF_RESULT: {text.strip()}"
    independent = re.search(
        rf"STAFF_RESULT:\s*independent_review\s+(PASS{STAFF_GRANT}|FIX-NEEDED)\s+#(\d+)\s+@({VETO_PIN})",
        text,
        re.IGNORECASE,
    )
    if independent:
        decision = "approve" if independent.group(1).upper() == "PASS" else "changes"
        text = f"STAFF_RESULT: review {decision} #{independent.group(2)} @{independent.group(3)}"
    if not text or "STAFF_RESULT:" not in text:
        return ReviewVerdict(verdict=None, pr_number=None, outcome="", status="needs_input")

    match = _VERDICT_RE.search(text)
    if match is not None:
        verdict = match.group(1).lower()
        pr = int(match.group(2))
        head_sha = (match.group(3) or "").lower()
        suffix = " (same-provider)" if same_provider else ""
        at_sha = f" @{head_sha}" if head_sha else ""
        outcome = f"review {verdict} #{pr}{at_sha}{suffix}"
        return ReviewVerdict(
            verdict=verdict,
            pr_number=pr,
            outcome=outcome,
            status="succeeded",
            same_provider=same_provider,
            head_sha=head_sha,
        )

    return ReviewVerdict(
        verdict=None,
        pr_number=None,
        outcome="",
        status="failed",
        error="Malformed review verdict: expected 'STAFF_RESULT: review approve|changes|escalate #<pr>'",
    )


def parse_outcome(text: str, *, same_provider: bool = False) -> str:
    """Extract queryable outcome string for a review run; empty if absent or invalid."""
    res = parse_review_verdict(text, same_provider=same_provider)
    return res.outcome if res.status == "succeeded" else ""


def _role_providers(roster: Mapping[str, Any] | None, role: str) -> list[str] | None:
    spec = roster.get(role) if roster is not None else None
    providers = getattr(spec, "providers", None)
    return list(providers) if providers else None


def _fail_fast_unhealthy_providers(candidates: list[str]) -> tuple[list[str], list[str]]:
    """Fail-fast split of ``candidates`` by provider_auth_preflight status (#4250).

    Deferred import avoids a cycle: ``staff.review_metrics`` imports from this module.
    """
    from staff.provider_auth_preflight import provider_auth_cache_snapshot  # noqa: PLC0415
    from staff.review_metrics import select_available_reviewer, unhealthy_providers  # noqa: PLC0415

    unhealthy = unhealthy_providers(provider_auth_cache_snapshot())
    if not unhealthy:
        return candidates, []
    return select_available_reviewer(candidates, unhealthy)


def _drop_restricted_explicit_provider(clean_params: dict[str, Any], repo: str) -> None:
    """Drop a caller-supplied ``antigravity`` reviewer for a Gemini-restricted repo (#4888).

    Post: for a restricted ``repo``, ``provider`` (and its ``model``) is removed and
    ``rejected_provider`` records it, so selection re-runs with the restricted-repo
    filter. Any other provider, or any unrestricted repo, is left untouched.
    """
    from staff.role_provider_chains import is_antigravity_restricted_repo

    explicit = str(clean_params.get("provider") or "").strip().lower()
    if explicit != "antigravity" or not is_antigravity_restricted_repo(repo):
        return
    log.warning("review dispatch: ignoring explicit provider 'antigravity' for restricted repo %s (#4888)", repo)
    clean_params.pop("provider", None)
    clean_params.pop("model", None)
    clean_params["rejected_provider"] = "antigravity"


def prepare_review_params(
    params: dict[str, Any],
    default_role: str = REVIEWER_ROLE,
    roster: Mapping[str, Any] | None = None,
    store: Any = None,
    gh_probe: CommitTrailerProbe | None = None,
) -> dict[str, Any]:
    """Validate, filter and enrich parameters for staff.review_pr dispatch.

    Pre: ``params["pr"]``, when present, is an integer PR number (callers validate it).
    Post: ``provider`` is set. The reviewer comes from the role's ``providers`` in
    ``roster`` and differs in family from the author found in ``store`` or in the PR's
    ``Agent-Id`` trailers via ``gh_probe``; a same-family fallback tags the prompt with
    ``SAME_PROVIDER_TAG``.
    """
    clean_params = {k: v for k, v in params.items() if k not in FORBIDDEN_REVIEW_KEYS}

    role = str(clean_params.get("reviewer") or default_role)
    if roster is not None and role not in roster:
        log.warning("Role '%s' not loaded; falling back to fleet-critic", role)
        role = "fleet-critic"

    repo = str(clean_params.get("repo") or "").strip()
    pr = clean_params.get("pr")
    focus = str(clean_params.get("focus") or DEFAULT_REVIEW_FOCUS)
    clean_params["role"] = role
    prompt = (
        f"Review PR #{pr} in {repo}. Focus: {focus}. {DEFECT_ONLY_REVIEW_POLICY} "
        f"Advisory only: post a comment review ending in "
        f"'STAFF_RESULT: review approve|changes|escalate #{pr} @<head_sha7>'. "
        "Never request changes or block."
    )
    if role == REVIEWER_ROLE:
        # fleet-review's own `roles:` list covers the PR author's pre-push self-review,
        # not the Code Reviewer's post-hoc pass, so role-based skill matching in
        # resolve_dispatch_bundle() would miss it; request it by name instead (#3618).
        clean_params["skill"] = "fleet-review"

    _drop_restricted_explicit_provider(clean_params, repo)
    if not clean_params.get("provider"):
        branch = str(clean_params.get("branch") or clean_params.get("head_ref") or "")
        author = (
            detect_author_provider(
                repo=repo,
                pr_number=int(pr),
                branch=branch,
                store=store,
                gh_probe=gh_probe,
                author_login=str(clean_params.get("author_login") or ""),
            )
            if pr and repo
            else None
        )
        role_spec = roster.get(role) if roster is not None else None
        candidates = list(_role_providers(roster, role) or DEFAULT_REVIEWER_PROVIDERS)
        healthy, skipped = _fail_fast_unhealthy_providers(candidates)
        if skipped:
            log.warning(
                "review dispatch: skipping provider(s) %s for failed auth preflight (fail-fast, #4250)",
                skipped,
            )
            clean_params["skipped_providers"] = skipped
        sel = select_reviewer_provider(author, healthy, role_spec=role_spec, repo=repo)
        clean_params["provider"] = sel.provider
        if sel.model:
            clean_params["model"] = sel.model
        if sel.same_provider:
            prompt = f"{prompt} {SAME_PROVIDER_TAG}"

    if pr and repo and not clean_params.get("head_sha"):
        resolved_sha = _resolve_pr_head_sha(repo, int(pr), gh_probe)
        if resolved_sha:
            clean_params["head_sha"] = resolved_sha
    clean_params["prompt"] = prompt
    return clean_params


# Serialises the dedupe check with the submit that persists the queued run, so two
# verifications of one PR (a worker finish and a recheck) cannot both pass the check.
# The thread lock covers one process; ``_review_claim`` adds an ``flock`` on a file next
# to the shared runs DB so uvicorn workers (``WORKERS > 1``) are serialised too.
MAX_AUTO_REVIEW_ATTEMPTS = 2  # the first review plus one retry after it fails
_AUTO_REVIEW_LOCK = threading.Lock()


@contextmanager
def _review_claim(store: Any) -> Iterator[None]:
    """Hold the auto-review claim across threads and, where ``fcntl`` exists, processes."""
    with _AUTO_REVIEW_LOCK:
        db_path = getattr(store, "path", None)
        try:
            import fcntl
        except ImportError:  # pragma: no cover - Windows has no fcntl; one process there
            fcntl = None  # type: ignore[assignment]
        if fcntl is None or not isinstance(db_path, str | Path):  # a stub store has no file to lock beside
            yield
            return
        with Path(f"{db_path}.auto-review.lock").open("w") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)  # type: ignore[attr-defined]
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]


def _verdict_text_from_run(run: Any) -> str:
    return str(getattr(run, "outcome", "") or getattr(run, "last_line", "") or "")


def _recorded_verdict_head_sha(run: Any) -> str:
    parsed = parse_review_verdict(_verdict_text_from_run(run))
    return parsed.head_sha if parsed.status == "succeeded" else ""


def _review_run_satisfies_obligation(run: Any, head_sha: str | None) -> bool:
    """Whether ``run`` counts as a review for the current head (#4249).

      Queued or running runs always block. A succeeded verdict bound to another head does
    not block after the PR head moves. Without ``head_sha``, behaviour matches the legacy
    PR-only dedupe.
    """
    status = str(getattr(run, "status", "") or "")
    if status == "failed":
        return False
    if status in ("queued", "running"):
        return True
    if not head_sha:
        return True
    recorded = _recorded_verdict_head_sha(run)
    if recorded:
        from coordination.merge_shepherd_exact_head import head_sha_matches  # noqa: PLC0415

        return head_sha_matches(recorded, head_sha)
    return False


def _resolve_pr_head_sha(repo: str, pr_number: int, gh_probe: CommitTrailerProbe | None) -> str | None:
    if gh_probe is None:
        return None
    getter = getattr(gh_probe, "get_pull_head_sha", None)
    if not callable(getter):
        return None
    try:
        sha = getter(repo, int(pr_number))
    except Exception:
        log.warning("auto-review: could not read PR #%s head on %s", pr_number, repo, exc_info=True)
        return None
    text = str(sha or "").strip().lower()
    return text or None


def _already_reviewed(
    store: Any,
    repo: str,
    pr_number: int,
    role: str = REVIEWER_ROLE,
    *,
    head_sha: str | None = None,
) -> bool:
    """Whether this PR needs no new ``role`` review run at ``head_sha`` (#4249).

    A review that is queued, running, or succeeded at the same head counts. A succeeded
    verdict at an older head does not. A review that ended ``failed`` does not block, so
    the PR's next verification queues one more attempt, up to MAX_AUTO_REVIEW_ATTEMPTS
    (#1662), counting failures at the same head when ``head_sha`` is known.
    """
    target = f"PR #{pr_number}"
    runs = store.list_runs_for_target(role=role, repo=repo, target_ref=target)  # retries included
    if any(_review_run_satisfies_obligation(r, head_sha) for r in runs):
        return True
    attempts: list[Any] = []
    for run in runs:
        if getattr(run, "retry_of", ""):
            continue
        if str(getattr(run, "status", "") or "") != "failed":
            continue
        if head_sha:
            recorded = _recorded_verdict_head_sha(run)
            if recorded:
                from coordination.merge_shepherd_exact_head import head_sha_matches  # noqa: PLC0415

                if not head_sha_matches(recorded, head_sha):
                    continue
        attempts.append(run)
    return len(attempts) >= MAX_AUTO_REVIEW_ATTEMPTS


def _store_path(store: Any) -> Path | None:
    path = getattr(store, "path", None)
    if not isinstance(path, str | Path):
        return None
    return Path(path).expanduser().resolve()


def auto_review_if_eligible(
    rec: Any,
    verdict: Any,
    *,
    store: Any = None,
    runner: Any = None,
    gh_probe: CommitTrailerProbe | None = None,
) -> bool:
    """Submit an advisory code review when a run's PR reaches 'verified' on a P0/P1 repo.

    Opt-in via ``STAFF_AUTO_REVIEW``. Submits through ``runner.submit``, the thread-safe
    path the scheduler uses, because verification runs on plain threads where the
    event-loop bridge is unavailable (#1579). A PR that already has a code-reviewer run
    is skipped, so ``recheck_runs`` re-verifying it never queues a second review.
    Post: returns True only when a review run was queued; never raises.
    """
    setting = os.environ.get("STAFF_AUTO_REVIEW", "0").strip().lower()
    if setting not in ("1", "true", "yes"):
        return False

    if getattr(verdict, "verification", None) != "verified":
        return False

    pr_number = getattr(verdict, "pr_number", None)
    if not pr_number:
        return False

    if getattr(rec, "role", "") == REVIEWER_ROLE:
        return False

    repo = getattr(rec, "repo", "")
    if repo not in review_scope_repos():
        return False

    try:
        if runner is None:
            from staff.runner import get_runner

            runner = get_runner()
        runner_store = getattr(runner, "store", None)
        if store is None:
            store = runner_store
        elif runner_store is not None:
            review_store_path = _store_path(store)
            runner_store_path = _store_path(runner_store)
            if (
                review_store_path is not None
                and runner_store_path is not None
                and review_store_path != runner_store_path
            ):
                log.warning(
                    "auto-review: refusing PR #%s on %s because verification and runner store identity mismatch",
                    pr_number,
                    repo,
                )
                return False
        params = prepare_review_params(
            {"repo": repo, "pr": int(pr_number)},
            roster=runner.roles(),
            store=store,
            gh_probe=gh_probe if gh_probe is not None else GhCliCommitProbe(),
        )
        from staff.plan import RunRequest

        reviewer = params["role"]  # code-reviewer, or its fleet-critic fallback
        probe = gh_probe if gh_probe is not None else GhCliCommitProbe()
        head_sha = str(params.get("head_sha") or "").strip() or _resolve_pr_head_sha(repo, int(pr_number), probe)
        with _review_claim(store):
            if _already_reviewed(store, repo, int(pr_number), role=reviewer, head_sha=head_sha):
                log.info(
                    "auto-review: PR #%s on %s already has a %s run at head %s; skipped",
                    pr_number,
                    repo,
                    reviewer,
                    (head_sha[:7] if head_sha else "?"),
                )
                return False
            run = runner.submit(
                RunRequest(
                    role=reviewer,
                    provider=params["provider"],
                    model=params.get("model"),
                    repo=repo,
                    pr=int(pr_number),
                    head_sha=head_sha or "",
                    prompt=params["prompt"],
                    requested_by=AUTO_REVIEW_REQUESTER,
                    thread_id=getattr(rec, "thread_id", "") or "",
                )
            )
    except Exception as exc:  # noqa: BLE001 - auto-review must never break verification
        log.warning("auto-review: PR #%s on %s not dispatched: %s", pr_number, repo, exc, exc_info=True)
        return False
    log.info("auto-review: queued %s for PR #%s on %s with %s", run.id, pr_number, repo, params["provider"])
    return True


@dataclass(frozen=True)
class CodeReviewerRunOutcome:
    status: str
    failure_class: str
    retryable: bool
    error: str
    remediation: str
    error_event: str = ""

    def as_tuple(self) -> tuple[str, str, bool, str, str]:
        return (self.status, self.failure_class, self.retryable, self.error, self.remediation)


def _post_bound_independent_exact_head_verdict(
    *,
    result_line: str,
    status: str,
    failure_class: str,
    retryable: bool,
    error: str,
    remediation: str,
    repo: str,
    reviewer_model: str,
    expected_pr_number: int | None,
) -> CodeReviewerRunOutcome | None:
    from staff.independent_exact_head_verdict import (  # noqa: PLC0415
        VerdictContextMismatch,
        VerdictPostError,
        fetch_pull_head_sha,
        parse_independent_exact_head_staff_result,
        publish_independent_exact_head_verdict,
        validate_independent_verdict_against_run,
    )

    indep = parse_independent_exact_head_staff_result(result_line)
    if indep is None:
        return None
    if status == "cancelled":
        return CodeReviewerRunOutcome(status, failure_class, retryable, error, remediation)
    if expected_pr_number is None:
        return CodeReviewerRunOutcome(
            status="failed",
            failure_class="invalid_output",
            retryable=False,
            error="Independent exact-head STAFF_RESULT on a non-PR review run",
            remediation="Code-reviewer independent verdicts require a PR-targeted run.",
        )
    try:
        head_sha = fetch_pull_head_sha(repo, expected_pr_number)
        validate_independent_verdict_against_run(
            indep,
            expected_pr_number=expected_pr_number,
            expected_head_sha=head_sha,
        )
        publish_independent_exact_head_verdict(
            repo=repo,
            pr_number=expected_pr_number,
            verdict=indep.verdict,
            head_sha=head_sha,
            reviewer_model=reviewer_model,
        )
    except VerdictContextMismatch as exc:
        return CodeReviewerRunOutcome(
            status="failed",
            failure_class="invalid_output",
            retryable=False,
            error=str(exc),
            remediation="STAFF_RESULT must name this run's PR and current head SHA.",
            error_event=str(exc),
        )
    except VerdictPostError as exc:
        msg = str(exc)
        rem = (
            "Independent exact-head verdict comment could not be posted with the "
            "Runner Dashboard GitHub App identity; check hub GITHUB_APP_* and issues write."
        )
        if exc.http_status == 403:
            rem += " (HTTP 403 — wrong App identity or missing permission.)"
        return CodeReviewerRunOutcome(
            status="failed",
            failure_class="provider_error",
            retryable=False,
            error=msg,
            remediation=rem,
            error_event=msg,
        )
    return CodeReviewerRunOutcome(status, failure_class, retryable, error, remediation)


def finalize_code_reviewer_run(
    *,
    status: str,
    failure_class: str,
    retryable: bool,
    error: str,
    remediation: str,
    result_line: str,
    same_provider: bool,
    repo: str,
    reviewer_model: str,
    expected_pr_number: int | None,
) -> CodeReviewerRunOutcome:
    """Parse review output and post independent exact-head verdicts (#4323)."""
    indep_out = _post_bound_independent_exact_head_verdict(
        result_line=result_line,
        status=status,
        failure_class=failure_class,
        retryable=retryable,
        error=error,
        remediation=remediation,
        repo=repo,
        reviewer_model=reviewer_model,
        expected_pr_number=expected_pr_number,
    )
    if indep_out is not None:
        return indep_out

    review_verdict = parse_review_verdict(result_line, same_provider=same_provider)
    if review_verdict.status == "needs_input":
        return CodeReviewerRunOutcome(
            status="needs_input",
            failure_class="needs_input",
            retryable=retryable,
            error=error,
            remediation="Review completed without emitting a STAFF_RESULT verdict line.",
        )
    if review_verdict.status == "failed":
        return CodeReviewerRunOutcome(
            status="failed",
            failure_class="invalid_output",
            retryable=retryable,
            error=review_verdict.error or "Malformed review verdict line",
            remediation="Review completed with a malformed STAFF_RESULT line.",
        )
    if review_verdict.status == "succeeded" and review_verdict.verdict == "approve" and expected_pr_number is None:
        return CodeReviewerRunOutcome(
            status="failed",
            failure_class="invalid_output",
            retryable=False,
            error="Approve STAFF_RESULT on a review run that targets no pull request",
            remediation="An approve verdict needs a PR-targeted run, so that it can be published and read back.",
        )
    if review_verdict.status == "succeeded" and review_verdict.verdict == "approve" and expected_pr_number is not None:
        from coordination.merge_shepherd_exact_head import head_sha_matches  # noqa: PLC0415
        from staff.independent_exact_head_verdict import (  # noqa: PLC0415
            VerdictPostError,
            fetch_pull_head_sha,
        )
        from staff.staff_github_pr_review import (  # noqa: PLC0415
            build_advisory_approve_review_body,
            ensure_runner_dashboard_formal_approve,
        )

        try:
            head_sha = fetch_pull_head_sha(repo, expected_pr_number)
            if review_verdict.head_sha and not head_sha_matches(review_verdict.head_sha, head_sha):
                return CodeReviewerRunOutcome(
                    status="failed",
                    failure_class="invalid_output",
                    retryable=False,
                    error=(f"STAFF_RESULT head @{review_verdict.head_sha} does not match the PR head @{head_sha}"),
                    remediation="STAFF_RESULT must name this run's PR and current head SHA.",
                )
            body = build_advisory_approve_review_body(pr_number=expected_pr_number, head_sha=head_sha)
            ensure_runner_dashboard_formal_approve(
                repo=repo,
                pr_number=expected_pr_number,
                head_sha=head_sha,
                body=body,
            )
        except VerdictPostError as exc:
            msg = str(exc)
            rem = (
                "Advisory approve verdict could not be posted as a formal GitHub APPROVE "
                "review with the Runner Dashboard App identity."
            )
            if exc.http_status == 403:
                rem += " (HTTP 403 — missing pull_requests:write or wrong App identity.)"
            return CodeReviewerRunOutcome(
                status="failed",
                failure_class="provider_error",
                retryable=False,
                error=msg,
                remediation=rem,
                error_event=msg,
            )
    return CodeReviewerRunOutcome(status, failure_class, retryable, error, remediation)


def _publish_review_aborted_barrier(
    *, repo: str, pr_number: int | None, head_sha: str | None, failure_class: str, error: str
) -> CodeReviewerRunOutcome | None:
    """Fail-closed: publish a barrier when the review never produced a verdict (#4992 / #5021).

    Pre: ``pr_number`` is ``None`` for non-PR runs, or a positive PR number.
    Post: returns ``None`` only when ``pr_number is None`` or the barrier was posted and read back;
    returns a failed ``CodeReviewerRunOutcome`` if ``head_sha`` is missing or the barrier itself
    cannot be posted (fail-closed, never silently skipped).
    """
    if pr_number is None:
        return None
    sha = str(head_sha or "").strip()
    if not sha:
        return CodeReviewerRunOutcome(
            status="failed",
            failure_class=failure_class or "infrastructure_error",
            retryable=False,
            error="Abort barrier cannot be published without a bound head_sha.",
            remediation="Re-dispatch review with bound head_sha.",
        )
    from staff.independent_exact_head_verdict import VerdictPostError, publish_review_aborted_barrier  # noqa: PLC0415

    try:
        publish_review_aborted_barrier(
            repo=repo, pr_number=pr_number, head_sha=sha, failure_class=failure_class, error=error
        )
    except VerdictPostError as exc:
        return CodeReviewerRunOutcome(
            status="failed",
            failure_class=failure_class or "infrastructure_error",
            retryable=False,
            error=str(exc),
            remediation="Abort barrier failed to post to GitHub.",
        )
    return None


def maybe_finalize_code_reviewer_run(
    *,
    role: str,
    rc: int,
    store: Any,
    run_id: str,
    status: str,
    failure_class: str,
    retryable: bool,
    error: str,
    remediation: str,
    result_line: str,
    same_provider: bool,
    repo: str,
    reviewer_model: str,
    expected_pr_number: int | None,
    head_sha: str | None = None,
) -> tuple[str, str, bool, str, str]:
    if role != "code-reviewer":
        return status, failure_class, retryable, error, remediation
    # A Stop hook may fail after STAFF_RESULT (e.g. whole-tree ruff on untouched main debt).
    # Bind the verdict to the PR head anyway; keep the run's failed status for operators.
    has_staff_result = "STAFF_RESULT:" in (result_line or "")
    if rc != 0 and not has_staff_result:
        barrier_outcome = _publish_review_aborted_barrier(
            repo=repo, pr_number=expected_pr_number, head_sha=head_sha, failure_class=failure_class, error=error
        )
        if barrier_outcome is not None:
            return barrier_outcome.as_tuple()
        return status, failure_class, retryable, error, remediation
    out = finalize_code_reviewer_run(
        status=status,
        failure_class=failure_class,
        retryable=retryable,
        error=error,
        remediation=remediation,
        result_line=result_line,
        same_provider=same_provider,
        repo=repo,
        reviewer_model=reviewer_model,
        expected_pr_number=expected_pr_number,
    )
    if out.error_event:
        store.append_event(run_id, "error", out.error_event)
    if out.status == "needs_input" or (out.status == "failed" and out.failure_class == "invalid_output"):
        barrier_outcome = _publish_review_aborted_barrier(
            repo=repo,
            pr_number=expected_pr_number,
            head_sha=head_sha,
            failure_class=out.failure_class or out.status,
            error=out.error,
        )
        if barrier_outcome is not None:
            return barrier_outcome.as_tuple()
    return out.status, out.failure_class, out.retryable, out.error, out.remediation
