"""Independent exact-head PR acceptance reviews (FIX-NEEDED / PASS at @sha)."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from shared_scripts.field_lines import LEAD, FieldReader, plain
from shared_scripts.live_markdown import has_stray_control, live_markdown, with_lf_endings
from shared_scripts.model_families import (
    UNMAPPED_FAMILY,
    commit_messages,
    declared_review_families,
    every_commit_family,
    families_in,
    known_families,
    review_families,
)
from shared_scripts.strict_model_form import commit_models_are_strict, review_model_is_strict

INDEPENDENT_REVIEW_MARKER = "Independent Exact-Head Acceptance Review"

RUNNER_DASHBOARD_BOT_LOGIN = "d-sorg-runner-dashboard[bot]"

#: Provider family of every fleet reviewer App bot login (RD #4804, replay of UD #16080).
#: Headless CLI lanes publish their verdicts through their own organization App, so one of
#: these logins authenticates the comment even when the hub never relayed it. The hub App is
#: deliberately absent: it republishes another provider's verdict, so its login names no
#: provider and its rows stay judged by the marker's model token alone.
FLEET_REVIEWER_PROVIDER_FAMILIES: dict[str, str] = {
    "d-sorgclaudeagent[bot]": "anthropic",
    "d-sorgcodexagent[bot]": "openai",
    "d-sorggeminiagent[bot]": "google",
}

TRUSTED_INDEPENDENT_REVIEWER_LOGINS = frozenset({RUNNER_DASHBOARD_BOT_LOGIN, *FLEET_REVIEWER_PROVIDER_FAMILIES})

#: Fleet Apps whose *objections* are authenticated but whose approvals are not. Every lane can
#: publish through the shared fleet bot, so its PASS names no provider and stays untrusted
#: (#4323); a FIX-NEEDED it files is still a real veto and must hold the head (RM#3152, GM#5994).
#: One exception: ``shared_login_pass`` decides each PASS on its own (RM #3436, #5615).
SHARED_REVIEWER_LOGIN = "d-sorggeneralagent[bot]"
VETO_ONLY_PUBLISHER_LOGINS = frozenset({SHARED_REVIEWER_LOGIN})

#: Provider ids and lane-id words that name a family, mirroring ``staff.review.PROVIDER_FAMILY``.
#: The backend copy cannot import this module and this one cannot import the backend (#4359),
#: so the vocabulary is duplicated here and pinned by a test rather than shared.
_AUTHOR_PROVIDER_TOKENS: dict[str, str] = {
    "claude": "anthropic",
    "anthropic": "anthropic",
    # Bare Claude tier aliases configured in staff_model_tiers.json (#5644 item 3).
    "opus": "anthropic",
    "sonnet": "anthropic",
    "haiku": "anthropic",
    "codex": "openai",
    "gpt": "openai",
    "openai": "openai",
    "gemini": "google",
    "agy": "google",
    "antigravity": "google",
    "google": "google",
    "cursor": "cursor",
    # cursor-agent's configured composer tier model (#5644 item 3).
    "composer": "cursor",
    "qwen": "alibaba",
    "alibaba": "alibaba",
    "grok": "xai",
    "xai": "xai",
    "deepseek": "deepseek",
    # glm-5.3-flash:cloud is a configured tier model (claude-ollama/ollama rows);
    # without these tokens it named no family and could never satisfy one (#5644 item 3).
    "glm": "zhipu",
    "zhipu": "zhipu",
    # Muse lane ids (#5644 item 1): lanes declare ``muse-ember-1.1``, which named no family.
    "muse": "muse",
}

#: The only verdict that clears a review gate.
ACCEPT_VERDICT = "PASS"
#: Verdicts that object to a head and hold it until it is answered.
VETO_VERDICTS = frozenset({"FIX-NEEDED", "BLOCKED"})
#: A rejecting reviewer's own retraction; it retires their veto and approves nothing.
WITHDRAWN_VERDICT = "WITHDRAWN"
#: An infrastructure abort: the required review never ran, so the head stays unreviewed (#4992).
#: Deliberately *not* a veto: a barrier is a fact about the run, not a reviewer objection, and a
#: strictly later independent PASS at the same head is a genuine re-review that clears it.
REVIEW_ABORTED_VERDICT = "REVIEW-ABORTED"

# Mirror backend/head_sha.py for the standalone guard (no backend imports).
REVIEW_PIN = r"[0-9a-fA-F]{7,64}(?=$|[\s`*'\",;:!?)\]]|\.(?!\w))"
# Only objections bind at loose punctuation. A PASS or withdrawal can clear a hold.
VETO_PIN = r"[0-9a-fA-F]{7,64}(?![0-9a-zA-Z])"
MARKER_VERDICT = rf"FIX-NEEDED|BLOCKED|(?:PASS|WITHDRAWN)(?=(?:\*\*)?\s*@{REVIEW_PIN})"
STAFF_GRANT = rf"(?!\s+#\d+\s+@(?!{REVIEW_PIN}))"

# Retain historical six-digit objections for unbound-veto checks. Grants still require REVIEW_PIN.
_MARKER_PIN = r"[0-9a-fA-F]{6,64}(?![0-9a-zA-Z])"
#: Bold or code between the word and the pin is read only for an objection (#5615).
_VERDICT_AT_SHA = re.compile(
    rf"(?P<verdict>REVIEW-ABORTED(?=\s*@)|(?:PASS|WITHDRAWN)(?=\s*@{REVIEW_PIN})|FIX-NEEDED|BLOCKED)"
    rf"[\s*_`~]*@[\s*_`~]*(?P<sha>{_MARKER_PIN})",
    re.IGNORECASE,
)
#: Structured backend verdict line, mirroring ``staff.review.parse_review_verdict``.
#: The hub relay publishes objections this way without the marker header, so a
#: marker-only read misses a standing veto (RD#4805 replay, #4884).
_STAFF_RESULT = re.compile(
    rf"STAFF_RESULT:\s*(?:review\s+(?P<word>approve{STAFF_GRANT}|changes|escalate)"
    rf"|independent_review\s+(?P<std>PASS{STAFF_GRANT}|FIX-NEEDED))"
    rf"\s+#(?P<pr>\d+)\s+@(?P<sha>{VETO_PIN})",
    re.IGNORECASE,
)
#: ``STAFF_RESULT`` words that object to a head.
_STAFF_VETO_WORDS = frozenset({"changes", "fix-needed"})
#: The same objection without a commit. A line that names one is read by ``_STAFF_RESULT``.
_UNPINNED_STAFF_VETO = re.compile(
    rf"{LEAD}STAFF_RESULT[ \t]*:[ \t]*(?:review[ \t]+changes|independent_review[ \t]+FIX-NEEDED)\b[^@]*", re.IGNORECASE
)
_FENCED_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_QUOTED_LINE = re.compile(r"(?m)^\s*>.*$")
#: A verdict declaration that carries no marker header (#4954). The ``VERDICT`` label has to open
#: the line, so narrative such as ``LGTM, PASS@<sha>`` stays prose and approves nothing (#4885).
#: Decorative markup (``**``, backticks, list dashes, heading hashes) is allowed around the label
#: and the verdict word, because fleet lanes format the line several ways. Every verdict word is
#: read here, not only approvals: the last declaration on the review is the one that governs, so
#: a later objection still outranks an earlier approval.
_UNMARKED_VERDICT = re.compile(
    r"^[ \t\-#*]*VERDICT[ \t]*:[ \t*`]*(?P<verdict>APPROVED|APPROVE|PASS|FIX-NEEDED|BLOCKED|WITHDRAWN|REVIEW-ABORTED)"
    r"\b",
    re.IGNORECASE,
)
#: An approving verdict line in the WP-1 variants lanes type (#5076): the verdict word may be
#: ``PASS`` or ``APPROVED``, and a parenthetical qualifier (``(`APPROVED`)``) may sit between it
#: and the ``@sha``. The exact head is still required on the line.
_UNMARKED_APPROVAL = re.compile(
    r"^[ \t\-#*]*VERDICT[ \t]*:[ \t*`]*(?P<verdict>APPROVED|APPROVE|PASS)"
    r"(?:[ \t*`]*\([ \t*`]*(?:APPROVED|APPROVE|PASS)[ \t*`]*\))?"
    rf"[ \t*`.!]*@[ \t`]*(?P<sha>{REVIEW_PIN})",
    re.IGNORECASE,
)
#: A prose exact-head declaration (``head 95514d69``, ``Exact Head SHA: `35058efd` ``). It only
#: binds an approving verdict line that names no commit itself, and only when the body declares
#: one distinct head that GitHub's ``commit_id`` then confirms (#5076). The filler between
#: ``head`` and the SHA is limited to separators and a few prose words (#5193, PR 5189 review
#: 6425764615: ``Exact-head re-review at `b5e80a4d` ``, ``Head is still `b5e80a4d` ``).
_HEAD_DECLARATION = re.compile(
    r"\bhead(?:[ \t_-]*sha)?"
    r"(?:[ \t:*`\u2014\u2013-]+(?:is(?:[ \t]+still)?|still|unchanged|remains?(?:[ \t]+still)?|re-?review[ \t]+at))?"
    rf"[ \t:*`\u2014\u2013-]*(?P<sha>{REVIEW_PIN})",
    re.IGNORECASE,
)
#: Field-list verdict form (``- Commit: <sha>`` ... ``- Verdict: FIX-NEEDED``) used by acceptance
#: reviews that never write ``FIX-NEEDED @sha`` (RM#3152, GM#5994). Only blocking verdicts are
#: read this way, so the form can hold a head but never approve or retract anything. Any list
#: marker, bold or code is read (#5615); fenced and quoted lists are ignored.
_VERDICT_FIELDS = FieldReader(
    {
        "commit": ("commit", "commit sha", "head", "head sha", "exact head", "exact head sha"),
        "verdict": ("verdict", "final verdict", "review verdict", "overall verdict"),
    }
)
_OBJECTION_WORD = (
    r"FIX(?:ES)?[\W_]*NEEDED|BLOCKED|REQUEST(?:ING)?[\W_]*CHANGES|CHANGES[\W_]*(?:REQUESTED|REQUIRED|NEEDED)|REJECT(?:ED)?|FAIL(?:ED)?"
    r"|NEEDS[\W_]*(?:WORK|FIX(?:ES)?|CHANGES)|NOT[\W_]+(?:PASS|APPROVED?|READY)|DO[\W_]+NOT[\W_]+MERGE"
)
#: The first verdict word of a value decides, so ``PASS (the FIX-NEEDED items are fixed)`` is no objection.
_FIRST_VERDICT_WORD = re.compile(
    rf"(?<![^\W_])(?:(?P<objection>{_OBJECTION_WORD})|PASS|APPROVED?|WITHDRAWN|REVIEW-ABORTED)(?![^\W_])",
    re.IGNORECASE,
)
#: ``Verdict`` under other words or without a colon: a heading over the verdict, ``My verdict is
#: FIX-NEEDED`` or ``Verdict \u2014 FIX-NEEDED``.
_VERDICT_HEADING = re.compile(
    rf"{LEAD}(?:[a-z0-9'.)]+[ \t]+){{0,4}}verdict(?:[ \t]+(?:is|was)\b)?(?P<value>[\W_].*)?$", re.IGNORECASE
)
#: A line that opens with the objection itself: ``FIX-NEEDED`` alone or before a mark, or any
#: objection with its commit.
_BARE_OBJECTION = re.compile(
    rf"{LEAD}(?:(?:result|decision|outcome|status)[ \t]*:[\W_]*)?(?P<value>FIX[\W_]*NEEDED[ \t]*"
    rf"(?:[^\w\s].*|at\b.*)?|(?:{_OBJECTION_WORD})[ \t]*@[\W_]*[0-9a-f]{{6,64}}(?![0-9a-z]).*)",
    re.IGNORECASE,
)
_SHA = re.compile(r"(?<![0-9a-z])[0-9a-f]{7,64}(?![0-9a-z])", re.IGNORECASE)
_PINNED_SHA = re.compile(r"(?:@|\bat\b)[\W_]{0,20}(?P<sha>[0-9a-f]{6,64})(?![0-9a-z])", re.IGNORECASE)
#: A fence that surely hides text. One in a list item or an indented block may end early.
_FENCE_LINE = re.compile(r" {0,3}(?P<marks>`{3,}(?=[^`]*$)|~{3,})(?P<info>.*)")
#: The reviewer's model token, from ``(lane / model)``. A bare token may not contain a slash:
#: the separator before it is the only slash the heading carries. A provider-qualified id
#: (``agy/gemini-4-neon-high``, the form fleet lanes publish) is read only inside backticks,
#: so an unquoted ``(a / b/c)`` and a triple ``(a / b / c)`` still resolve to no model (#5332).
_REVIEWER_MODEL = re.compile(
    rf"{re.escape(INDEPENDENT_REVIEW_MARKER)}[ \t]*\([^()/\r\n]+/[ \t]*"
    r"(?:`(?P<qualified>[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)?)`"
    r"|(?P<model>[a-z0-9][a-z0-9._-]*))[ \t]*\)",
    re.IGNORECASE,
)
#: The note after a heading's marker, on the same line or bracketed on the next one with text.
_HEADING_NOTE = re.compile(r"[ \t*_#`]*(?:\n\s*(?=[(\[]))?(?P<note>[^\n]*(?:/[ \t]*\n[^\n]*)?)")
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_ANY_CASE_MARKER = re.compile(re.escape(INDEPENDENT_REVIEW_MARKER), re.IGNORECASE)
#: The marker line a shared-login PASS needs: it opens its line and names a model in a code span.
#: Case-sensitive, like the parser, so both read the same marker (PR 5616 review).
#: The lane needs a letter or digit, so a blank one names no reviewer.
_SHARED_LOGIN_MARKER = re.compile(
    rf"^[ \t#*_]*(?P<marker>{re.escape(INDEPENDENT_REVIEW_MARKER)})"
    r"[ \t]*\([^)\n`]*?[A-Za-z0-9][^)\n`]*/[ \t]*`[^`\n]+`[ \t]*\)",
    re.MULTILINE,
)
#: The whole verdict line of a shared-login PASS: an optional label, PASS and exactly 40 hex digits.
_POSITIVE_VERDICT_LINE = re.compile(
    r"[ \t#*_`]*(?P<label>Verdict[*_ \t]*:[*_` \t]*)?PASS[ \t]*@[ \t]*(?P<sha>[0-9a-f]{40})[*_` \t.]*",
    re.IGNORECASE,
)
#: Fences ``_FENCED_BLOCK`` cannot strip reliably, so text inside them could pass for live prose.
_UNSTRIPPED_FENCE = re.compile(r"~{3}|`{4}")
_AGENT_MODEL_LABEL = re.compile(r"^agent-model:(.+)$", re.IGNORECASE)
_AGENT_LABEL = re.compile(r"^agent:(.+)$", re.IGNORECASE)
_MODEL_TRAILER = re.compile(r"^Model:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_AGENT_ID_TRAILER = re.compile(r"^Agent-Id:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_FLEET_AGENT_BOT_LOGIN = re.compile(r"^d-sorg-?(?P<agent>[a-z0-9-]+?)-?agent\[bot\]$", re.IGNORECASE)
_KNOWN_BOT_AUTHOR_MODELS: dict[str, str] = {
    "codex-scheduled-tasks[bot]": "codex",
}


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
    source_id: str = ""
    source_snippet: str = ""
    reviewer_families: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SharedLoginEvidence:
    """What a gate must have read before a shared-login PASS can count.

    ``commits`` are the raw REST commit rows, ``author_families`` any families the
    gate knows from other signals, and ``posts`` every comment and review it read.
    """

    head_sha: str
    commits: Any
    posts: Sequence[Any]
    author_families: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PullContributor:
    """One lane that authored a non-merge commit on a pull request (#5336)."""

    login: str = ""
    model: str = ""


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
    full_shas = {s for s in pool if len(s) in (40, 64)}
    if not full_shas:
        return True
    prefix = shorter
    matches = [s for s in full_shas if s.startswith(prefix)]
    return len(matches) == 1 and matches[0].startswith(longer)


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


def reviewer_login_family(login: str) -> str:
    """Provider family of a fleet reviewer App bot; ``""`` for the hub relay or any other login."""
    return FLEET_REVIEWER_PROVIDER_FAMILIES.get((login or "").strip().lower(), "")


def author_provider_family(author_model: str) -> str:
    """Provider family named by an author's declared model or lane id, or ``""`` when unrecognised.

    Guards read ``agent-model:<id>``/``Agent-Id: <id>``, which is a lane slug rather than a
    provider id, so the family is the first token that names one: ``agy-desk-001`` is Google,
    ``agent:claude`` is Anthropic, an unrecognised slug resolves to nothing.
    """
    for token in re.split(r"[^a-z0-9]+", normalize_model_token(author_model)):
        family = _AUTHOR_PROVIDER_TOKENS.get(token)
        if family:
            return family
    return ""


def reviewer_is_same_provider_lane(reviewer_login: str, author_model: str) -> bool:
    """True when the reviewer's App bot and the PR author are authenticated as one provider.

    The marker's model token is self-declared prose, so on its own it lets a Claude lane
    approve a Claude PR by naming a different model. The App login is not authorable by the
    commenter, so it closes that gap for the logins this module trusts (#4804).
    """
    family = reviewer_login_family(reviewer_login)
    return bool(family) and family == author_provider_family(author_model)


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


def author_label_models(labels: Sequence[str]) -> list[str]:
    """Every model or agent named by an ``agent:`` or ``agent-model:`` label."""
    found: list[str] = []
    for label in labels:
        lowered = label.strip().lower()
        match = _AGENT_MODEL_LABEL.match(lowered) or _AGENT_LABEL.match(lowered)
        if match:
            found.append(match.group(1).strip())
    return found


def author_model_from_commit_messages(messages: Sequence[str]) -> str:
    for message in reversed(messages):
        for pattern in (_MODEL_TRAILER, _AGENT_ID_TRAILER):
            match = pattern.search(message)
            if match:
                return match.group(1).strip()
    return ""


def author_model_from_login(login: str) -> str:
    """Infer an author model/agent token from a fleet PR bot login, or ``""``.

    Precondition: ``login`` is a ``str``.
    Postcondition: returns a normalized lowercase model/agent token for recognized
    fleet coding-agent bot logins (e.g. ``d-sorgclaudeagent[bot]`` -> ``"claude"``),
    or ``""`` for humans and non-fleet bots (e.g. ``dependabot[bot]``).
    """
    if not isinstance(login, str):
        raise TypeError("login must be a str")
    normalized = normalize_model_token(login)
    if not normalized:
        return ""
    if normalized in _KNOWN_BOT_AUTHOR_MODELS:
        return _KNOWN_BOT_AUTHOR_MODELS[normalized]
    match = _FLEET_AGENT_BOT_LOGIN.match(normalized)
    if match:
        return match.group("agent").strip("-")
    return ""


def resolve_author_model(
    *,
    labels: Sequence[str] = (),
    commit_messages: Sequence[str] = (),
    author_login: str = "",
) -> str:
    """Resolve the PR author model with precedence: labels > commit trailers > bot login.

    Precondition: ``labels`` and ``commit_messages`` are sequences of strings and
    ``author_login`` is a ``str``.
    Postcondition: returns the resolved author model string, or ``""`` when none
    of the sources identify a model or fleet bot.
    """
    return (
        author_model_from_labels(labels)
        or author_model_from_commit_messages(commit_messages)
        or author_model_from_login(author_login)
    )


#: GitHub lists at most this many commits for a PR, so a list this long may be partial.
PR_COMMITS_ENDPOINT_CAP = 250


def contributors_from_commits(commits: Sequence[Mapping[str, Any]], *, head_sha: str = "") -> list[PullContributor]:
    """Every lane that authored a commit on the PR, with the model that commit declares (#5336).

    Pre: ``commits`` holds REST rows from ``/pulls/{pr}/commits``.
    Post: one :class:`PullContributor` per distinct ``(author.login, declared model)``
    pair, in commit order. Every multi-parent commit counts: its author is a
    contributor unless the merge is proven pure by merge-tree equality against its
    actual parents, and REST commit rows carry no such proof (#5337). A message
    lacking ``Conflicts:`` or a trailer therefore never drops a hand-resolved merge.

    Raises ``ValueError`` (fail closed, #5337 review): an empty history, a
    non-mapping or half-formed row (no SHA, a non-mapping ``author``/``commit``, a
    non-string login or message), a non-merge row naming neither login nor model,
    or — when ``head_sha`` is named — a history that does not contain that head.
    Silently dropping such rows let an unreadable contributor set read as an
    independent one.

    Why per commit: :func:`resolve_author_model` reads the trailers of the *latest*
    commit, so a lane that wrote an earlier commit disappears once a later commit
    declares a different model. Judges independence against this set instead.
    """
    if isinstance(commits, (str, bytes)) or not isinstance(commits, Sequence) or len(commits) == 0:
        raise ValueError("empty or unreadable commit history")
    if len(commits) >= PR_COMMITS_ENDPOINT_CAP:
        raise ValueError("commit history reaches the endpoint cap and may be partial")
    contributors: list[PullContributor] = []
    seen: set[tuple[str, str]] = set()
    shas: list[str] = []
    for item in commits:
        if not isinstance(item, Mapping):
            raise ValueError("commit history holds a non-mapping row")
        sha = item.get("sha")
        if not isinstance(sha, str) or not sha.strip():
            raise ValueError("commit row names no SHA")
        shas.append(sha.strip())
        author = item.get("author")
        if author is not None and not isinstance(author, Mapping):
            raise ValueError("commit row author is not a mapping")
        login_value = author.get("login") if isinstance(author, Mapping) else None
        if login_value is not None and not isinstance(login_value, str):
            raise ValueError("commit row author login is not a string")
        login = (login_value or "").strip()
        commit = item.get("commit")
        if not isinstance(commit, Mapping):
            raise ValueError("commit row carries no commit object")
        message = commit.get("message")
        if not isinstance(message, str):
            raise ValueError("commit row message is not a string")
        parents = item.get("parents") or []
        if not isinstance(parents, Sequence) or isinstance(parents, (str, bytes)):
            raise ValueError("commit row parents is not a list")
        model = author_model_from_commit_messages([message])
        key = (normalize_model_token(login), normalize_model_token(model))
        if key == ("", ""):
            raise ValueError("commit row names neither an author login nor a model")
        if key in seen:
            continue
        seen.add(key)
        contributors.append(PullContributor(login=login, model=model))
    if head_sha:
        if not isinstance(head_sha, str) or not head_sha.strip():
            raise ValueError("commit history check needs a head SHA")
        if not any(head_sha_matches(sha, head_sha, known_shas=shas) for sha in shas):
            raise ValueError("commit history does not name the head commit")
    return contributors


def _identity_families(login: str, model: str) -> frozenset[str]:
    """Provider families this identity names, by App login or by declared model token."""
    families = {reviewer_login_family(login), author_provider_family(model)}
    return frozenset(family for family in families if family)


def reviewer_matches_contributor(row: IndependentHeadReview, contributor: PullContributor) -> bool:
    """Whether ``row``'s reviewer is ``contributor`` by login, model id or provider family.

    Post: True for any shared axis; an identity naming no family matches only on
    login or on an identical model token.
    """
    if contributor.login and normalize_model_token(row.reviewer_login) == normalize_model_token(contributor.login):
        return True
    if contributor.model and row.reviewer_model and not models_are_independent(contributor.model, row.reviewer_model):
        return True
    return bool(
        _identity_families(row.reviewer_login, row.reviewer_model)
        & _identity_families(contributor.login, contributor.model)
    )


def comment_author_login(item: Mapping[str, Any]) -> str:
    user = item.get("user")
    if isinstance(user, Mapping):
        return str(user.get("login") or "").strip()
    return ""


def is_trusted_independent_reviewer_comment(item: Mapping[str, Any]) -> bool:
    """Verdict comments count when an App the fleet operates published them (#4323, #4804).

    Post: the hub relay plus the three fleet reviewer App bots; a human or external login is
    never trusted, so a well-formed marker from one of them still yields no verdict row.
    """
    login = comment_author_login(item)
    if not login:
        return False
    return login.lower() in {name.lower() for name in TRUSTED_INDEPENDENT_REVIEWER_LOGINS}


def _line_snippet(text: str, pos: int = 0) -> str:
    """Return a bounded single-line snippet around ``pos`` for disarm diagnostics."""
    if not text:
        return ""
    start = text.rfind("\n", 0, max(0, pos)) + 1
    end = text.find("\n", max(0, pos))
    line = text[start:] if end == -1 else text[start:end]
    return " ".join(line.split())[:120]


def _with_source(row: IndependentHeadReview, *, source_id: str = "", source_snippet: str = "") -> IndependentHeadReview:
    return replace(row, source_id=source_id or row.source_id, source_snippet=source_snippet or row.source_snippet)


def _is_quoted(line: str) -> bool:
    """True for a ``>`` line, as ``_QUOTED_LINE`` reads it, one line at a time so blank runs stay cheap."""
    return line.lstrip().startswith(">")


def _heading_families(body: str) -> frozenset[str]:
    """Families the last unquoted review heading names for its reviewer.

    Post: empty when the heading names no model. A model written in a form
    ``_REVIEWER_MODEL`` cannot read counts by the families its text names, and one that
    names none is unmapped, so the publisher's login never stands in for it (#5615).
    """
    prose = "\n".join("" if _is_quoted(line) else line for line in with_lf_endings(body).split("\n"))
    markers = list(_ANY_CASE_MARKER.finditer(prose))
    if not markers:
        return frozenset()
    model = _matched_reviewer_model(_REVIEWER_MODEL.match(prose, markers[-1].start()))
    if model:
        return families_in(model)
    found = _HEADING_NOTE.match(prose, markers[-1].end())
    note = _URL.sub("", plain(found["note"])) if found else ""
    # Inside brackets any separator may set the model off from the lane.
    split = re.split(r"[/|,;:\u2013\u2014]" if note.lstrip()[:1] in {"(", "["} else "/", note, maxsplit=1)
    if len(split) == 1:
        return known_families(note)
    return known_families(note) | families_in(split[1].strip() or "?")


def _with_families(row: IndependentHeadReview, body: str) -> IndependentHeadReview:
    """``row`` carrying every model family its login, heading and ``Model:`` lines name.

    A login filed in place of a missing model declares nothing, so it is not read as one.
    """
    families = review_families(row.reviewer_login, body) | _heading_families(body)
    if row.reviewer_model != row.reviewer_login:
        families |= families_in(row.reviewer_model)
    return replace(row, reviewer_families=families)


def _declares_unmapped_model(row: IndependentHeadReview) -> bool:
    """True when ``row`` names a model of no known family, so it can never clear a gate (#5615)."""
    return UNMAPPED_FAMILY in row.reviewer_families


def _format_veto_reason(head_sha: str, row: IndependentHeadReview | None) -> str:
    base = f"independent exact-head review is {row.verdict if row else 'FIX-NEEDED'} at {head_sha}"
    if row is None:
        return base
    ref = row.source_id or row.html_url
    if not ref:
        return base
    if row.source_snippet:
        return f"{base} (source {ref}: {row.source_snippet!r})"
    return f"{base} (source {ref})"


def parse_independent_review_comment(
    body: str,
    *,
    created_at: str = "",
    html_url: str = "",
    reviewer_login: str = "",
) -> IndependentHeadReview | None:
    # Model, verdict, and head are one block. A quoted earlier marker must not
    # lend its model to a later PASS (RM #3140, the RD #4836 relay).
    idx = body.rfind(INDEPENDENT_REVIEW_MARKER)
    if idx < 0:
        return None
    segment = body[idx:]
    # The last marker block alone declares the reviewer, so a quoted earlier
    # heading cannot lend its model and a later case-variant heading cannot
    # hijack one (match anchors at the block start, unlike search).
    model_match = _REVIEWER_MODEL.match(segment)
    reviewer_model = _matched_reviewer_model(model_match)
    # The structured field-form veto is the block's declared verdict; an inline ``PASS @old``
    # in its prose is narrative and must not outrank it (#4887 exact-head review).
    paired = _paired_field_veto(segment)
    if paired is not None:
        verdict, head_sha = paired.verdict, paired.sha
    else:
        verdict_match = _VERDICT_AT_SHA.search(segment)
        if verdict_match is None:
            return None
        verdict = verdict_match.group("verdict").upper()
        head_sha = verdict_match.group("sha")
    if verdict in VETO_VERDICTS and not reviewer_model:
        # An unnamed objection still binds: like a CHANGES_REQUESTED row it is filed under its
        # publisher, otherwise ``models_are_independent`` drops it whenever the author is known.
        reviewer_model = reviewer_login
    elif verdict == WITHDRAWN_VERDICT and not reviewer_model and reviewer_login.lower() in VETO_ONLY_PUBLISHER_LOGINS:
        reviewer_model = reviewer_login  # unnamed vetoes from this login are filed under it
    return IndependentHeadReview(
        verdict=verdict,
        head_sha=head_sha,
        reviewer_model=reviewer_model,
        created_at=created_at,
        html_url=html_url,
        reviewer_login=reviewer_login,
    )


def _spaced_staff_colon(text: str) -> str:
    """``text`` with ``STAFF_RESULT :`` written as the parser expects."""
    return re.sub(r"STAFF_RESULT[ \t]{1,9}:", "STAFF_RESULT:", text, flags=re.IGNORECASE)


def _marked_up_staff_veto(line: str) -> re.Match[str] | None:
    """An objection in a ``STAFF_RESULT`` line that bold or code splits. An approval is never read this way."""
    match = _STAFF_RESULT.search(_spaced_staff_colon(plain(line)))
    return match if match and (match["word"] or match["std"]).lower() in _STAFF_VETO_WORDS else None


def parse_staff_result_comment(
    body: str,
    *,
    pr_number: int | None = None,
    created_at: str = "",
    html_url: str = "",
    reviewer_login: str = "",
) -> IndependentHeadReview | None:
    """Structured ``STAFF_RESULT`` verdict line without a marker header (#4884, RD#4805).

    Pre: ``body`` is the comment text of an already-trusted publisher; fenced blocks
    and quoted lines are excluded, so a relayed quotation cannot bind a verdict.
    Post: an objection (``changes`` / ``FIX-NEEDED``) yields a blocking row whose model
    token is the publisher's login, matching the shepherd's comment gate; an approval
    yields a PASS row only when the App login authenticates a provider family (the hub
    relay republishes another provider, so its bare approvals name no reviewer).
    ``escalate`` and a line for another PR number yield nothing.
    """
    text = _QUOTED_LINE.sub("", _FENCED_BLOCK.sub("", body or ""))
    match = None
    for line in reversed(text.splitlines()):
        match = _STAFF_RESULT.search(line) or _marked_up_staff_veto(line)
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
    if word in _STAFF_VETO_WORDS:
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


def _unmarked_approval_verdict(
    item: Mapping[str, Any],
    *,
    created_at: str,
    html_url: str,
) -> IndependentHeadReview | None:
    """A formal ``APPROVED`` review whose body declares its verdict without a marker header (#4954).

    Pre: ``item`` is a REST review object in state ``APPROVED``; the caller has already tried the
    marker block and found nothing.
    Post: a PASS row bound to ``commit_id`` only when the publisher's App login authenticates a
    provider family (the hub relay republishes another provider, so it names no reviewer, #4323),
    the last line-opening verdict declaration survives fence and quotation stripping (a relayed
    quotation cannot approve) and approves the head, and the named commit is the one GitHub
    attests the review was filed against. The declaration may name the head inline
    (``VERDICT: PASS (`APPROVED`) @<sha>``) or in prose (``head <sha>`` plus
    ``**Verdict:** Approved.``), but a prose head only binds when the body names exactly one
    (#5076). The verb form ``Verdict: APPROVE.`` approves the same way (#5192): without it a
    reviewer's later APPROVED re-review yielded no PASS row and their own earlier
    CHANGES_REQUESTED kept standing at the same head. Anything else yields nothing: the
    approval *state* alone is still not evidence
    (#4885), and a declaration about a different commit contradicts the review it sits on.
    """
    login = comment_author_login(item)
    if not reviewer_login_family(login):
        return None
    text = _verdict_prose(with_lf_endings(str(item.get("body") or "")))
    match = None
    line = ""
    for candidate in reversed(text.splitlines()):
        match = _UNMARKED_VERDICT.match(candidate)
        if match is not None:
            line = candidate
            break
    if match is None or match.group("verdict").upper() not in {ACCEPT_VERDICT, "APPROVED", "APPROVE"}:
        return None
    approval = _UNMARKED_APPROVAL.match(line)
    if approval is not None:
        declared = approval.group("sha")
    elif "@" in line:
        return None
    else:
        heads = {found.group("sha").lower() for found in _HEAD_DECLARATION.finditer(text)}
        if len(heads) != 1:
            return None
        declared = next(iter(heads))
    commit_id = str(item.get("commit_id") or "").strip()
    if commit_id and not head_sha_matches(declared, commit_id):
        return None
    return IndependentHeadReview(
        verdict=ACCEPT_VERDICT,
        head_sha=commit_id or declared,
        reviewer_model=login,
        created_at=created_at,
        html_url=html_url,
        reviewer_login=login,
    )


# A metadata key may contain spaces, hyphens, or underscores (``Reviewer model``,
# ``Review-Pass``, ``reviewer_model``). Those fields stay inside the list (#4897).
_FIELD_META = re.compile(rf"{LEAD}[a-z][a-z0-9]*(?:[ \t_-][a-z0-9]+)*[ \t]*:", re.IGNORECASE)


@dataclass(frozen=True)
class _FieldVeto:
    """A blocking verdict line. ``sha`` is its commit, ``""`` when none can be read.

    ``pinned`` is True when the line itself names the commit.
    """

    verdict: str
    sha: str = ""
    pinned: bool = False


def _objection_prose(text: str) -> str:
    """``text`` without quoted lines and closed fences that start their own line.

    This errs toward showing, unlike :func:`_verdict_prose`: an unclosed or inline fence hides
    nothing, so it cannot drop an objection (#5615).
    """
    lines = text.splitlines()
    fences = [(at, found) for at, line in enumerate(lines) if (found := _FENCE_LINE.fullmatch(line))]
    hidden: set[int] = set()
    opened: tuple[int, str] | None = None
    for at, found in fences:
        marks = found["marks"]
        if opened is None:
            opened = (at, marks)
        elif marks.startswith(opened[1]) and not found["info"].strip():
            if not any("-->" in line for line in lines[opened[0] : at]):  # else it may open in a comment
                hidden.update(range(opened[0], at + 1))
            opened = None
    return "\n".join("" if at in hidden or _is_quoted(line) else line for at, line in enumerate(lines))


def _objection_in(value: str, *, opens: bool = False) -> _FieldVeto | None:
    """The objection a verdict ``value`` states, or ``None``. ``opens`` requires it to come first."""
    word = _FIRST_VERDICT_WORD.search(value)
    if word is None or not word["objection"] or (opens and re.search(r"[^\W_]", value[: word.start()])):
        return None
    pin = _PINNED_SHA.search(value, word.end())
    verdict = "BLOCKED" if word["objection"].upper() == "BLOCKED" else "FIX-NEEDED"
    return _FieldVeto(verdict, pin["sha"] if pin else "", pinned=pin is not None)


def _verdict_events(prose: str) -> Iterator[str | _FieldVeto | None]:
    """What each line of ``prose`` adds to a field list, in order.

    Yields a commit SHA, an objection, or ``None`` for a line that ends the list. Blank and
    other metadata lines yield nothing.
    """
    waiting = False  # A blank ``Verdict:`` or a ``Verdict`` heading takes the next line with text.
    for line in prose.splitlines():
        text = plain(line)
        if not text.strip():
            continue
        fields = _VERDICT_FIELDS.read(line)
        if waiting and not fields:
            waiting = False
            objection = _objection_in(text, opens=True)
            if objection:
                yield objection
                continue
        waiting = False
        for field in fields:
            if field.key == "commit":
                sha = _SHA.search(field.value)
                if sha:
                    yield sha.group()
                continue
            waiting = field.last and not re.search(r"[^\W_]", field.value)
            objection = _objection_in(field.value)
            if objection:
                yield objection
        if fields:
            continue
        if _UNPINNED_STAFF_VETO.fullmatch(text):
            yield _FieldVeto("FIX-NEEDED")
            continue
        heading = _VERDICT_HEADING.match(text)
        value = (heading["value"] or "") if heading else ""
        objection = _objection_in(value, opens=True) if heading else None
        bare = _BARE_OBJECTION.fullmatch(text)
        if objection is None and bare:
            objection = _objection_in(bare["value"], opens=True)
        if objection:
            yield objection
        elif heading and not re.search(r"[^\W_]", value):
            waiting = True
        elif not _FIELD_META.match(text):
            yield None


def _field_vetoes(segment: str) -> Iterator[_FieldVeto]:
    """Every blocking ``Verdict`` with the ``Commit`` of its list, ignoring fences and quotes (#4887).

    Pre: fenced and quoted text in ``segment`` is discarded before pairing.
    Post: one row per blocking verdict, in either field order. Metadata keys stay inside the
    list. A non-metadata line ends it, and a later commit does not borrow an earlier list's
    verdict. A verdict whose list names no readable commit has an empty ``sha``, so the
    caller can refuse it instead of missing it (#5615).
    """
    commit = ""
    verdict = ""
    for event in (*_verdict_events(_objection_prose(segment)), None):
        if isinstance(event, _FieldVeto) and event.pinned:
            yield event
        elif isinstance(event, _FieldVeto):
            if commit and verdict:
                # A second verdict opens the next list; its commit may still follow.
                yield _FieldVeto(verdict, commit)
                commit = verdict = ""
            verdict = verdict or event.verdict
        elif event is None:
            if verdict:
                yield _FieldVeto(verdict, commit)
            commit = verdict = ""
        elif event != commit:
            if commit and verdict:
                yield _FieldVeto(verdict, commit)
                verdict = ""
            # Verdict may be listed before Commit in the same field list (#4897).
            commit = event


def _paired_field_veto(segment: str) -> _FieldVeto | None:
    """The first field-list veto of one marker block that a ``Commit`` field binds, or ``None`` (#4887)."""
    return next((veto for veto in _field_vetoes(segment) if veto.sha and not veto.pinned), None)


def _unbound_objection_sha(body: str, head: str) -> str:
    """The commit an objection with no readable ``Commit`` is about.

    Post: ``head`` unless the live text names other commits only. A number that could be a
    comment id is not read as a commit.
    """
    named = [sha for sha in _SHA.findall(_objection_prose(body)) if not sha.isdigit()]
    if not named or any(head_sha_matches(sha, head) for sha in named):
        return head
    return named[0]


def _bound_field_vetoes(body: str, filed_at: str) -> list[_FieldVeto]:
    """Every blocking verdict line of ``body`` with its commit.

    One that names no commit is about ``filed_at``, the commit its post was filed at.
    """
    vetoes = list(_field_vetoes(body))
    unbound = _unbound_objection_sha(body, filed_at) if any(not veto.sha for veto in vetoes) else ""
    vetoes = [veto if veto.sha else replace(veto, sha=unbound) for veto in vetoes]
    return [veto for veto in vetoes if veto.sha]


def _field_veto_at(body: str, head: str) -> _FieldVeto | None:
    """The blocking verdict line of ``body`` that objects to ``head``, else its first one, or ``None``."""
    bound = _bound_field_vetoes(body, head)
    return next((veto for veto in bound if head_sha_matches(veto.sha, head)), bound[0] if bound else None)


def is_shared_reviewer_login(login: str) -> bool:
    """True for the general fleet App, which several model families share.

    GraphQL drops the ``[bot]`` suffix. Callers use this only to refuse, so both shapes match.
    """
    return login.strip().casefold().removesuffix("[bot]") == SHARED_REVIEWER_LOGIN.removesuffix("[bot]")


def _verdict_prose(text: str) -> str:
    """Drop fenced blocks and blockquotes. Keep inline code, where live verdicts are written."""
    return _QUOTED_LINE.sub("", _FENCED_BLOCK.sub("", text))


def _positive_verdict_sha(prose: str) -> str:
    """The SHA of the last block's verdict when its whole line is a PASS, else ``""``.

    Pre: ``prose`` holds the review marker. Post: the line checked is the one the
    parser read its verdict from, so no other line can vouch for it. An unlabelled
    line must start its own paragraph, or it may finish a sentence such as ``NOT``.
    """
    segment = prose[prose.rfind(INDEPENDENT_REVIEW_MARKER) :]
    verdict = _VERDICT_AT_SHA.search(segment)
    if verdict is None:
        return ""
    start = segment.rfind("\n", 0, verdict.start()) + 1
    positive = _POSITIVE_VERDICT_LINE.fullmatch(segment[start:].split("\n", 1)[0].rstrip("\r"))
    if positive is None or (not positive["label"] and segment[:start].split("\n")[-2:-1] not in ([""], ["\r"])):
        return ""
    return normalize_model_token(positive["sha"])


def _live_marked_review(body: str) -> IndependentHeadReview | None:
    """The review block of a shared-login ``body``, or ``None`` when it is ambiguous.

    Post: a row parsed from the live prose only. The last marker in any letter case is the one
    :func:`parse_independent_review_comment` reads, and it opens its line and names a lane and a
    model in a code span. A body with a fence the stripper cannot remove yields nothing.
    """
    if _UNSTRIPPED_FENCE.search(body) or "```" in _verdict_prose(body):
        return None
    prose = _verdict_prose(live_markdown(body))
    mentions = [match.start() for match in _ANY_CASE_MARKER.finditer(prose)]
    headings = [match.start("marker") for match in _SHARED_LOGIN_MARKER.finditer(prose)]
    if not mentions or not headings or mentions[-1] != headings[-1]:
        return None
    parsed = parse_independent_review_comment(prose)
    if parsed is None or _positive_verdict_sha(prose) != normalize_model_token(parsed.head_sha):
        return None
    return parsed


def _filed_at_head(item: Mapping[str, Any], head: str) -> bool:
    """False for a review object GitHub does not bind to the full ``head``.

    An issue comment has none of the review keys, so its body alone names the head. Anything
    carrying one of them is a review and needs an accepting state and ``commit_id == head``.
    """
    if not {"state", "submitted_at", "commit_id"} & item.keys():
        return True
    state = str(item.get("state") or "").strip().upper()
    commit_id = normalize_model_token(str(item.get("commit_id") or ""))
    return state in {"APPROVED", "COMMENTED"} and commit_id == head


def _objects_to_head(post: Any, head_sha: str) -> bool:
    """True for a live objection at ``head_sha`` in any form this module reads, or an unreadable post.

    A dismissed review objects to nothing. An objection that names no commit is about the
    commit GitHub recorded for its review, or about ``head_sha`` when there is none.
    """
    if not isinstance(post, Mapping):
        return True
    state = str(post.get("state") or "").strip().upper()
    if state == "DISMISSED":
        return False
    commit_id = str(post.get("commit_id") or "").strip()
    if state == "CHANGES_REQUESTED" and (not commit_id or head_sha_matches(commit_id, head_sha)):
        return True
    body = with_lf_endings(str(post.get("body") or ""))
    prose = _objection_prose(body)
    cited = [
        match.group("sha") for match in _VERDICT_AT_SHA.finditer(prose) if match["verdict"].upper() in VETO_VERDICTS
    ]
    cited += [veto.sha for veto in _bound_field_vetoes(body, commit_id or head_sha)]
    cited += [
        match.group("sha")
        for match in _STAFF_RESULT.finditer(_spaced_staff_colon(plain(prose)))
        if (match["word"] or match["std"]).lower() in _STAFF_VETO_WORDS
    ]
    return any(head_sha_matches(sha, head_sha) for sha in cited)


def shared_login_pass(
    item: Mapping[str, Any], *, author_login: str, evidence: SharedLoginEvidence
) -> IndependentHeadReview | None:
    """The shared-login PASS in ``item`` that may bind the head, or ``None`` (RM #3436, #5615).

    Pre: ``item`` was published by ``SHARED_REVIEWER_LOGIN``. Post: a row only for
    a live PASS at the full head SHA under a marker line whose model family is
    known and wrote no commit, on a pull another login opened, with every commit
    attributed to a family, models named only in the strict form of
    :mod:`shared_scripts.strict_model_form`, and no objection at the head from anyone. The row holds
    the verdict, head and model that were checked, never a quoted block's. A body
    with a control character or line separator other than CRLF, CR, LF or tab is refused.
    """
    author = author_login.strip()
    if not author or is_shared_reviewer_login(author):
        return None
    head = normalize_model_token(evidence.head_sha)
    if not _filed_at_head(item, head):
        return None
    body = with_lf_endings(str(item.get("body") or ""))
    if has_stray_control(body):
        return None
    parsed = _live_marked_review(body)
    if parsed is None or parsed.verdict != ACCEPT_VERDICT or normalize_model_token(parsed.head_sha) != head:
        return None
    if not commit_models_are_strict(commit_messages(evidence.commits) or ()):
        return None
    if not review_model_is_strict(body, _verdict_prose(live_markdown(body))):
        return None
    written_by = every_commit_family(evidence.commits)
    reviewed_by = declared_review_families(parsed.reviewer_model, body)
    if not written_by or not reviewed_by:
        return None
    if reviewed_by & (written_by | evidence.author_families):
        return None
    if any(_objects_to_head(post, head) for post in (item, *evidence.posts)):
        return None
    return parsed


def _objection_first(
    parsed: IndependentHeadReview | None, body: str, *, head: str, filed: IndependentHeadReview
) -> IndependentHeadReview | None:
    """``parsed``, or the objection in ``body`` that it leaves out (#5615).

    Pre: ``head`` is the commit under review, or ``""`` when the caller does not know it;
    ``filed`` holds the publisher and time of the post. Post: a blocking verdict line at
    ``head`` outranks any other verdict in the same post, and one at another commit is
    returned only when nothing else was read.
    """
    if parsed is not None and parsed.verdict in VETO_VERDICTS and (not head or head_sha_matches(parsed.head_sha, head)):
        return parsed
    veto = _field_veto_at(body, head)
    if veto is None or (parsed is not None and not head_sha_matches(veto.sha, head)):
        return parsed
    marker = body.rfind(INDEPENDENT_REVIEW_MARKER)
    model = _matched_reviewer_model(_REVIEWER_MODEL.match(body, marker)) if marker >= 0 else ""
    return replace(filed, verdict=veto.verdict, head_sha=veto.sha, reviewer_model=model or filed.reviewer_model)


def _parse_published_verdict(
    item: Mapping[str, Any],
    *,
    created_at: str,
    pr_number: int | None = None,
    staff_result: bool = False,
    author_login: str = "",
    evidence: SharedLoginEvidence | None = None,
    head_sha: str = "",
) -> IndependentHeadReview | None:
    """Verdict row from a comment or review, honoured only for an authenticated fleet publisher.

    Trusted publishers contribute every verdict. Veto-only publishers contribute objections
    and their own retractions; their PASS needs ``evidence`` that satisfies
    :func:`shared_login_pass`, which also supplies the row.
    With ``staff_result`` an unmarked ``STAFF_RESULT`` line is read as a fallback (#4884). One
    that objects is read without it as well, and no verdict hides an objection at the head (#5615).
    """
    login = comment_author_login(item)
    trusted = is_trusted_independent_reviewer_comment(item)
    if not trusted and login.lower() not in VETO_ONLY_PUBLISHER_LOGINS:
        return None
    body = with_lf_endings(str(item.get("body") or ""))
    html_url = str(item.get("html_url") or "")
    source_id = str(item.get("id") or item.get("node_id") or "")
    parsed = parse_independent_review_comment(body, created_at=created_at, html_url=html_url, reviewer_login=login)
    commit_id = str(item.get("commit_id") or "").strip()
    if parsed is None:
        parsed = parse_staff_result_comment(
            body, pr_number=pr_number, created_at=created_at, html_url=html_url, reviewer_login=login
        )
        if parsed is not None and not staff_result and parsed.verdict not in VETO_VERDICTS:
            parsed = None
    if parsed is not None and commit_id and not head_sha_matches(parsed.head_sha, commit_id):
        parsed = None
    gate_head = head_sha or (evidence.head_sha if evidence is not None else "")
    if parsed is None and not gate_head and str(item.get("state") or "").strip().upper() == "APPROVED":
        # Only a gate needs the row: without a head, an approval that objects is just no approval.
        return None
    parsed = _objection_first(
        parsed,
        body,
        head=commit_id or gate_head,
        filed=IndependentHeadReview("", "", login, created_at, html_url, login),
    )
    if parsed is None:
        return None
    if not trusted and parsed.verdict not in VETO_VERDICTS | {WITHDRAWN_VERDICT}:
        live = shared_login_pass(item, author_login=author_login, evidence=evidence) if evidence is not None else None
        if live is None:
            return None
        parsed = replace(live, created_at=created_at, html_url=html_url, reviewer_login=login)
    snippet = _line_snippet(body, body.rfind(parsed.head_sha[:7]) if parsed.head_sha else 0)
    return _with_families(_with_source(parsed, source_id=source_id, source_snippet=snippet), body)


def parse_issue_comments(
    comments: Sequence[Mapping[str, Any]],
    *,
    pr_number: int | None = None,
    author_login: str = "",
    evidence: SharedLoginEvidence | None = None,
    head_sha: str = "",
) -> list[IndependentHeadReview]:
    """Verdict rows from REST issue comments. Without ``evidence`` no shared-login PASS counts.

    ``head_sha`` is the head the caller gates. An objection that names no commit holds that head,
    or the head in ``evidence`` (#5615).
    """
    rows: list[IndependentHeadReview] = []
    for item in comments:
        parsed = _parse_published_verdict(
            item,
            created_at=str(item.get("created_at") or ""),
            pr_number=pr_number,
            staff_result=True,
            author_login=author_login,
            evidence=evidence,
            head_sha=head_sha,
        )
        if parsed is not None:
            rows.append(parsed)
    return rows


def verdict_is_independent(
    row: IndependentHeadReview,
    author_model: str,
    *,
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> bool:
    """Whether a verdict row stands independent of every lane that wrote the PR.

    Three axes decide, in order. A reviewer matching any commit's author login,
    declared model or provider family is a contributor and never independent (#5336):
    independence is a property of the whole branch, not of the latest commit trailer.
    Then the model string (#4249): only a row carrying no parseable model token falls
    back to the authenticated App login family, which is the same unforgeable axis the
    merge shepherd gates on, so an identical model id is never laundered by a reviewer
    App that authenticates for another provider. A hub relay names no provider, so its
    unparseable-model rows stay inert (AD#5933 replay, #4884).
    A row sharing any of ``author_families`` is never independent (RM #3431, #5615), nor is
    one that declares an unmapped model.
    """
    if _declares_unmapped_model(row) or row.reviewer_families & author_families:
        return False
    if any(reviewer_matches_contributor(row, contributor) for contributor in contributors):
        return False
    if normalize_model_token(row.reviewer_model):
        return models_are_independent(author_model, row.reviewer_model)
    reviewer_family = reviewer_login_family(row.reviewer_login)
    author_family = author_provider_family(author_model)
    return bool(reviewer_family and author_family and reviewer_family != author_family)


def non_author_pass_for_unknown_author(
    row: IndependentHeadReview,
    author_login: str,
    *,
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> bool:
    """Whether ``row`` is a PASS provably filed by someone other than a modelless author (#4954).

    Pre: no author *model* resolved (no ``agent-model`` label, no ``Model:``/``Agent-Id:``
    trailer), so the model-string axis of :func:`verdict_is_independent` has nothing to
    compare, and the gate used to hold such a head forever — the AD#5995 collate dequeue.
    Post: True only for a PASS whose publishing App login authenticates a provider family
    (#4804) and differs from the PR author's own login. The App login is the half the
    commenter cannot forge; the hub relay stays excluded because it republishes other
    reviewers' verdicts, which could be the author's own (#4746). An empty author login
    compares against nothing, so callers without one keep the fail-closed hold.
    A commit contributor is never a non-author (#5336), nor is a row sharing any of
    ``author_families`` (RM #3431, #5615) or declaring an unmapped model.
    """
    if _declares_unmapped_model(row) or row.reviewer_families & author_families:
        return False
    if any(reviewer_matches_contributor(row, contributor) for contributor in contributors):
        return False
    if row.verdict != ACCEPT_VERDICT:
        return False
    reviewer = normalize_model_token(row.reviewer_login)
    author = normalize_model_token(author_login)
    return bool(reviewer_login_family(reviewer)) and bool(author) and reviewer != author


def parse_github_reviews(
    reviews: Sequence[Mapping[str, Any]],
    *,
    author_login: str = "",
    evidence: SharedLoginEvidence | None = None,
    head_sha: str = "",
) -> list[IndependentHeadReview]:
    """Verdict rows from GitHub PR review objects (the REST ``/pulls/{pr}/reviews`` shape).

    A CHANGES_REQUESTED submission is a formal objection bound to its commit whatever
    its body says: the dashboard publishes its own FIX-NEEDED verdict as a
    REQUEST_CHANGES review, so a comment-only read never sees it (#4782). COMMENTED
    contributes only marker verdicts from trusted publishers, the same rule as issue
    comments (#4323). An APPROVED submission adds the markerless verdict line too,
    because the lane's own approval click already pins the commit it judged (#4954).
    DISMISSED says nothing about an objection. Without ``evidence`` no shared-login
    PASS counts. ``head_sha`` is used as in :func:`parse_issue_comments`.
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
            # Without its commit it may be about this head, so it holds the head (#5615).
            objected = str(item.get("commit_id") or "").strip() or head_sha or (evidence.head_sha if evidence else "")
            if not objected:
                continue
            model_match = _REVIEWER_MODEL.search(body)
            reviewer_model = _matched_reviewer_model(model_match) or comment_author_login(item)
            source_id = str(item.get("id") or item.get("node_id") or "")
            rows.append(
                IndependentHeadReview(
                    verdict="FIX-NEEDED",
                    head_sha=objected,
                    reviewer_model=reviewer_model,
                    created_at=created_at,
                    html_url=html_url,
                    reviewer_login=comment_author_login(item),
                    source_id=source_id,
                    source_snippet=_line_snippet(body, 0) or "CHANGES_REQUESTED",
                )
            )
            continue
        if state not in {"COMMENTED", "APPROVED"}:
            continue
        parsed = _parse_published_verdict(
            item, created_at=created_at, author_login=author_login, evidence=evidence, head_sha=head_sha
        )
        if parsed is None and state == "APPROVED":
            parsed = _unmarked_approval_verdict(item, created_at=created_at, html_url=html_url)
            parsed = _with_families(parsed, body) if parsed is not None else None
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


def parse_utc_stamp(stamp: str) -> datetime | None:
    """Parse an ISO-8601 timestamp; naive or unparseable values return ``None`` (fail closed)."""
    text = (stamp or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def _publisher_key(model: str, login: str) -> tuple[str, str]:
    """Identity a withdrawal is filed under: its model token *and* its publishing App login.

    A retraction has to be matched to the objection it answers, and #4804 put several App bots on
    the trusted list whose comments can name the same self-declared model token. The login is the
    half the commenter cannot forge, so it belongs in the identity; ``""`` is a real key, naming a
    verdict row recorded with no publisher at all.
    """
    return (normalize_model_token(model), normalize_model_token(login))


def _latest_withdrawals(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
) -> dict[tuple[str, str], datetime]:
    """Newest dated retraction per ``(model, login)`` publisher at ``head_sha``.

    Keying by model alone lost a retraction whenever two trusted bots published a WITHDRAWN naming
    the same model token: only the later stamp survived, so the first publisher's own retraction
    was gone and its veto came back to life (#4818, relayed at RD#4805 ``bbe2c18a``).
    A retraction that declares an unmapped model retires nothing (#5615).
    """
    latest: dict[tuple[str, str], datetime] = {}
    for row in reviews:
        if _declares_unmapped_model(row):
            continue
        if row.verdict != WITHDRAWN_VERDICT or not row.reviewer_model or not head_sha_matches(row.head_sha, head_sha):
            continue
        stamp = parse_utc_stamp(row.created_at)
        if stamp is None:
            continue
        key = _publisher_key(row.reviewer_model, row.reviewer_login)
        if key not in latest or stamp > latest[key]:
            latest[key] = stamp
    return latest


def _latest_self_approvals(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
) -> dict[str, datetime]:
    """Newest dated PASS per provider-naming App login at ``head_sha`` (#4954).

    Keyed on the App login alone, and only for a login that authenticates a provider family. The
    model token is free text in the comment body, so it cannot prove who changed their mind: the
    hub relay republishes other reviewers' verdicts, which is why a PASS it carries under the same
    model token as its own earlier objection still answers nothing (#4746). A lane's own App bot
    can neither forge another lane's login nor disown its own, so the login is the identity that
    makes a later approval the reviewer's last word. A PASS that declares an unmapped model
    cannot approve, so it answers no objection either (#5615).
    """
    stamps: dict[str, datetime] = {}
    for row in reviews:
        if _declares_unmapped_model(row):
            continue
        if row.verdict != ACCEPT_VERDICT or not head_sha_matches(row.head_sha, head_sha):
            continue
        login = normalize_model_token(row.reviewer_login)
        if not reviewer_login_family(login):
            continue
        stamp = parse_utc_stamp(row.created_at)
        if stamp is None:
            continue
        if login not in stamps or stamp > stamps[login]:
            stamps[login] = stamp
    return stamps


def _self_approval_stamp(
    row: IndependentHeadReview,
    approvals: Mapping[str, datetime],
) -> datetime | None:
    """The PASS filed at the head by the same App login that objects in ``row``, or ``None``.

    A different login answers nothing, however it signs the objection, and a login that names no
    provider family (the hub relay, an external account) never supersedes at all.
    """
    login = normalize_model_token(row.reviewer_login)
    return approvals.get(login) if reviewer_login_family(login) else None


def _retirement_stamp(
    row: IndependentHeadReview,
    withdrawals: Mapping[tuple[str, str], datetime],
) -> datetime | None:
    """The retraction that answers veto ``row``, or ``None`` when nothing answers it.

    Two publishers qualify: the one that filed the objection, matched on ``(model, login)``, and a
    retraction recorded with no publisher at all, which keeps the model-only rule that predates
    #4804. The later of the two governs; a retraction from a *different* bot naming the same model
    answers nothing, which is what stops one trusted App from withdrawing another's veto.
    """
    stamps = [
        withdrawals[key]
        for key in (
            _publisher_key(row.reviewer_model, row.reviewer_login),
            (normalize_model_token(row.reviewer_model), ""),
        )
        if key in withdrawals
    ]
    return max(stamps) if stamps else None


def _veto_is_retired(
    row: IndependentHeadReview,
    withdrawals: Mapping[tuple[str, str], datetime],
    approvals: Mapping[str, datetime],
) -> bool:
    """True when ``row``'s objection at its head is cleared by that reviewer's own later word.

    Two answers retire a veto: the retraction that answers it (see :func:`_retirement_stamp`) and
    a PASS the same reviewer's App login posted at the same head *after* objecting (#4954). Another
    reviewer's approval answers nothing — outranking a detailed objection with a shallow PASS is
    how UD#16059 merged (#4778) — and neither does a PASS relayed under the same model token by the
    hub, which is what keeps a held PR out of the queue (#4746). Both candidates fail closed on
    ordering: the answer has to postdate the objection, since an equal timestamp proves nothing
    about which came last (#4782).
    """
    candidates = [
        stamp
        for stamp in (_retirement_stamp(row, withdrawals), _self_approval_stamp(row, approvals))
        if stamp is not None
    ]
    if not candidates:
        return False
    veto_stamp = parse_utc_stamp(row.created_at)
    return veto_stamp is not None and veto_stamp < max(candidates)


def withdrawn_reviewer_models(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
) -> frozenset[str]:
    """Reviewers whose objection at ``head_sha`` is retired by their own later word (normalised tokens).

    An unnamed retraction retires nothing, an undated one retires nothing, and — the
    ordering rule from #4782 — a WITHDRAWN recorded *before* the reviewer's own veto
    never clears it: retraction t=1 then objection t=2 leaves the objection standing.
    A PASS the objecting reviewer posts at the same head after objecting clears it the
    same way, without a separate retraction (#4954).

    The model token is the only identity this set can return, so a model is listed only when
    *every* objection filed under it is retired by its own publisher; a veto that another bot's
    retraction cannot answer keeps the whole model out of the set. Callers that must know which
    objection survives (arm paths) read :func:`unresolved_veto_at_head`, which is publisher-aware.
    """
    withdrawals = _latest_withdrawals(reviews, head_sha=head_sha)
    approvals = _latest_self_approvals(reviews, head_sha=head_sha)
    retired = {model for model, _login in withdrawals}
    standing: set[str] = set()
    for row in reviews:
        if row.verdict not in VETO_VERDICTS or not head_sha_matches(row.head_sha, head_sha):
            continue
        model = normalize_model_token(row.reviewer_model)
        if not model:
            continue
        if _veto_is_retired(row, withdrawals, approvals):
            retired.add(model)
        else:
            standing.add(model)
    return frozenset(retired - standing)


def _objection_binds(row: IndependentHeadReview, author_model: str) -> bool:
    """Whether an objection counts against a head written by ``author_model``.

    Post: independent by model id, or by authenticated provider family. Deliberately
    wider than :func:`verdict_is_independent`: the contributor rule (#5336) narrows who
    may approve, and must never silence who may object.
    """
    if models_are_independent(author_model, row.reviewer_model):
        return True
    reviewer_family = reviewer_login_family(row.reviewer_login)
    author_family = author_provider_family(author_model)
    return bool(reviewer_family and author_family and reviewer_family != author_family)


def unresolved_veto_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str = "",
) -> IndependentHeadReview | None:
    """The standing objection at ``head_sha``, or ``None`` when the head is clear.

    Arrival-order ranking lets one shallow PASS erase a detailed objection written against the
    very commit it names, which is how UD#16059 merged (#4778). Only a push (the objection stops
    matching the moved head), an explicit WITHDRAWN, or the objecting reviewer's own later PASS at
    that head retires it (#4954). Without ``author_model`` every named reviewer's objection binds.
    """
    if not head_sha:
        return None
    withdrawals = _latest_withdrawals(reviews, head_sha=head_sha)
    approvals = _latest_self_approvals(reviews, head_sha=head_sha)
    vetoes = [
        row
        for row in reviews
        if row.verdict in VETO_VERDICTS
        and not _veto_is_retired(row, withdrawals, approvals)
        and head_sha_matches(row.head_sha, head_sha)
        and (not author_model or _objection_binds(row, author_model))
    ]
    if not vetoes:
        return None
    return min(vetoes, key=lambda row: row.created_at or "")


def latest_independent_verdict_record_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    author_login: str = "",
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> tuple[IndependentHeadReview | None, str]:
    """The verdict row governing ``head_sha``, or ``None`` with the reason.

    Same selection as :func:`latest_independent_verdict_at_head` (a standing
    objection outranks a later PASS), but returns the row itself so an arm gate
    can cite *when* the verdict was recorded (#4831). With no resolvable author
    model, a PASS published by another fleet App login still governs (#4954).
    """
    veto = unresolved_veto_at_head(reviews, head_sha=head_sha, author_model=author_model)
    if veto is not None:
        return veto, veto.html_url
    eligible = _eligible_pass_rows(
        reviews,
        head_sha=head_sha,
        author_model=author_model,
        author_login=author_login,
        contributors=contributors,
        author_families=author_families,
    )
    if not eligible:
        return None, "no_independent_verdict_at_head"
    latest = max(eligible, key=lambda row: row.created_at or "")
    return latest, latest.html_url


def _eligible_pass_rows(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    author_login: str = "",
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> list[IndependentHeadReview]:
    """PASS rows at ``head_sha`` that count as independent verdicts (latest-winner rules aside)."""
    if author_model:
        return [
            row
            for row in reviews
            if row.verdict == ACCEPT_VERDICT
            and verdict_is_independent(row, author_model, contributors=contributors, author_families=author_families)
            and not reviewer_is_same_provider_lane(row.reviewer_login, author_model)
            and head_sha_matches(row.head_sha, head_sha)
        ]
    return [
        row
        for row in reviews
        if head_sha_matches(row.head_sha, head_sha)
        and non_author_pass_for_unknown_author(
            row, author_login, contributors=contributors, author_families=author_families
        )
    ]


def independent_passes_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    author_login: str = "",
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> tuple[tuple[str, str], ...]:
    """(login, created_at) of every eligible independent PASS at ``head_sha``, newest first.

    The stamp matters as well as the login (#5653 review): a PASS filed before a
    manual dequeue was withdrawn by that dequeue and cannot answer it, so the
    re-queue gate needs each PASS's time, not only its author's login.
    """
    rows = _eligible_pass_rows(
        reviews,
        head_sha=head_sha,
        author_model=author_model,
        author_login=author_login,
        contributors=contributors,
        author_families=author_families,
    )
    passes: list[tuple[str, str]] = []
    for row in sorted(rows, key=lambda r: r.created_at or "", reverse=True):
        login = (row.reviewer_login or "").strip()
        if login:
            passes.append((login, row.created_at or ""))
    return tuple(passes)


def independent_pass_logins_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    author_login: str = "",
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Logins of every eligible independent PASS at ``head_sha``, newest first (#5644 item 4).

    The latest PASS alone cannot answer a named manual dequeue when the dequeuer's
    own reapproval was followed by another App's PASS: every eligible PASS login
    must reach the re-queue gate so the dequeuer's own approval is not displaced.
    """
    logins: list[str] = []
    for login, _stamp in independent_passes_at_head(
        reviews,
        head_sha=head_sha,
        author_model=author_model,
        author_login=author_login,
        contributors=contributors,
        author_families=author_families,
    ):
        if login not in logins:
            logins.append(login)
    return tuple(logins)


def latest_independent_verdict_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    author_login: str = "",
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> tuple[str | None, str]:
    """The verdict governing ``head_sha`` (a standing objection outranks a later PASS), or (None, detail)."""
    row, detail = latest_independent_verdict_record_at_head(
        reviews,
        head_sha=head_sha,
        author_model=author_model,
        author_login=author_login,
        contributors=contributors,
        author_families=author_families,
    )
    return (row.verdict if row is not None else None), detail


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


def _pass_clears_review_abort_barrier(
    row: IndependentHeadReview,
    *,
    author_model: str,
    author_login: str,
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> bool:
    """Whether ``row`` is an independent re-review able to clear an abort barrier (#4992).

    Mirrors :func:`latest_independent_verdict_record_at_head`; with no author model only a
    fleet App PASS other than the author's own binds (#4954). A shared-login PASS never
    clears the barrier: the login does not prove which lane re-ran the review (#5615).
    """
    if is_shared_reviewer_login(row.reviewer_login):
        return False
    if author_model:
        return verdict_is_independent(
            row, author_model, contributors=contributors, author_families=author_families
        ) and not reviewer_is_same_provider_lane(row.reviewer_login, author_model)
    return non_author_pass_for_unknown_author(
        row, author_login, contributors=contributors, author_families=author_families
    )


def _format_review_abort_reason(head_sha: str, row: IndependentHeadReview) -> str:
    base = (
        f"independent exact-head review is {REVIEW_ABORTED_VERDICT} at {head_sha}: "
        "the required review did not run, so the head is unreviewed"
    )
    ref = row.source_id or row.html_url
    return f"{base} (source {ref})" if ref else base


def _review_abort_barrier_reason(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    author_login: str,
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> str | None:
    """Hold reason for an abort at ``head_sha``, or ``None`` once re-reviewed.

    Fail closed on a missing timestamp. Clearing needs a PASS at the same head *strictly*
    later than the newest abort, so the #4992 fail-open (a stale approval surviving a
    failed re-review) never releases the head.
    """
    aborts = [
        row for row in reviews if row.verdict == REVIEW_ABORTED_VERDICT and head_sha_matches(row.head_sha, head_sha)
    ]
    if not aborts:
        return None
    newest_abort = max(aborts, key=lambda row: row.created_at or "")
    abort_stamp = parse_utc_stamp(newest_abort.created_at)
    if abort_stamp is None or any(parse_utc_stamp(row.created_at) is None for row in aborts):
        return _format_review_abort_reason(head_sha, newest_abort)
    later_passes = [
        row
        for row in reviews
        if row.verdict == ACCEPT_VERDICT
        and head_sha_matches(row.head_sha, head_sha)
        and _pass_clears_review_abort_barrier(
            row,
            author_model=author_model,
            author_login=author_login,
            contributors=contributors,
            author_families=author_families,
        )
        and (stamp := parse_utc_stamp(row.created_at)) is not None
        and stamp > abort_stamp
    ]
    if later_passes:
        return None
    return _format_review_abort_reason(head_sha, newest_abort)


def independent_review_hold_reason(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    labels: Sequence[str] = (),
    unreadable: bool = False,
    known_shas: Sequence[str] = (),
    author_login: str = "",
    contributors: Sequence[PullContributor] = (),
    author_families: frozenset[str] = frozenset(),
) -> list[str]:
    """Signal 5: independent exact-head verdicts at the current head gate arm and merge.

    ``known_shas`` names the heads this PR has actually had (its current head plus
    the SHAs recorded on its commits). When supplied, an independent FIX-NEEDED
    pinned to a SHA outside that set holds the PR instead of vanishing as if it
    were a stale verdict retired by a push. With no declared author model the gate
    used to hold any head unreadably; now a PASS published by a fleet App login
    other than the author's own binds it, and only that fallback clears it (#4954).
    ``contributors`` names every lane that wrote a commit on the branch, so a verdict
    filed by any of them is never independent (#5336). ``author_families`` are the model
    families that wrote the pull; a PASS sharing one never counts (RM #3431, #5615).
    """
    if unreadable:
        return ["independent exact-head review state is unreadable"]
    if not independent_review_gate_active(reviews, author_model=author_model, labels=labels):
        return []
    if not head_sha:
        return ["PR head SHA is unknown; independent exact-head review cannot be verified"]
    unbound = _unbound_fix_needed_reasons(reviews, head_sha=head_sha, author_model=author_model, known_shas=known_shas)
    # An abort at this head outranks any earlier PASS (#4992): the head was never re-reviewed.
    barrier = _review_abort_barrier_reason(
        reviews,
        head_sha=head_sha,
        author_model=author_model,
        author_login=author_login,
        contributors=contributors,
        author_families=author_families,
    )
    if barrier:
        return [barrier] + unbound
    if not author_model:
        veto = unresolved_veto_at_head(reviews, head_sha=head_sha)
        if veto is not None:
            return [_format_veto_reason(head_sha, veto)]
        row, _detail = latest_independent_verdict_record_at_head(
            reviews,
            head_sha=head_sha,
            author_model="",
            author_login=author_login,
            contributors=contributors,
            author_families=author_families,
        )
        if row is not None:
            return unbound
        return unbound + ["independent exact-head verdict at current head cannot be verified (author model unknown)"]
    row, detail = latest_independent_verdict_record_at_head(
        reviews,
        head_sha=head_sha,
        author_model=author_model,
        author_login=author_login,
        contributors=contributors,
        author_families=author_families,
    )
    if row is not None and row.verdict in VETO_VERDICTS:
        return [_format_veto_reason(head_sha, row)] + unbound
    if row is not None and row.verdict == ACCEPT_VERDICT:
        return unbound
    if unbound:
        return unbound
    # #5644 item 5: a PASS pinned at this head that does not count (not
    # independent or untrusted) is a different refusal from no PASS at all.
    # Both still hold the head (fail-closed); only the wording says which.
    if any(r.verdict == ACCEPT_VERDICT and head_sha_matches(r.head_sha, head_sha) for r in reviews):
        return [
            "a PASS at current head was not counted (not independent or untrusted); "
            f"no independent exact-head verdict at current head ({detail})"
        ]
    return [f"no independent exact-head verdict at current head ({detail})"]
