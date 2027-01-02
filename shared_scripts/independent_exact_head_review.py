"""Independent exact-head PR acceptance reviews (FIX-NEEDED / PASS at @sha)."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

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
VETO_ONLY_PUBLISHER_LOGINS = frozenset({"d-sorggeneralagent[bot]"})

#: Provider ids and lane-id words that name a family are read live from the one model-family
#: registry (``config/model_family_registry.toml``, #5666), which ``staff.model_family_registry``
#: also loads: this module cannot import the backend and the finalizer cannot import us (#4359).
_REGISTRY_PATH = Path(__file__).resolve().parents[1] / "config" / "model_family_registry.toml"
_SLUG = re.compile(r"[a-z0-9][a-z0-9._/-]*")


@lru_cache(maxsize=4)
def _author_token_table(path: Path) -> dict[str, str]:
    """Token -> family from the registry at ``path``; raises when absent (fail closed)."""
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
        version, rows = (doc.get("schema_version"), doc.get("families")) if isinstance(doc, dict) else (None, None)
        if isinstance(version, bool) or version != 1 or not isinstance(rows, list) or not rows:
            raise ValueError("registry needs schema_version 1 and a non-empty families list")
        tokens: dict[str, str] = {}
        for row in rows:
            family, names = row["family"], row["author_tokens"]
            if not isinstance(family, str) or not _SLUG.fullmatch(family) or not isinstance(names, list):
                raise TypeError(f"malformed family row: {row!r}")
            for token in names:
                if not isinstance(token, str) or not _SLUG.fullmatch(token) or token in tokens:
                    raise ValueError(f"bad or duplicate author token {token!r} for {family!r}")
                tokens[token] = family
        return tokens
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"model-family registry missing: {path}") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"malformed model-family registry {path}: {exc}") from exc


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
_VERDICT_AT_SHA = re.compile(
    rf"(?P<verdict>REVIEW-ABORTED|{MARKER_VERDICT})\s*@(?P<sha>{_MARKER_PIN})",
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
#: read this way, so the form can hold a head but never approve or retract anything. The commit
#: and the verdict have to come from the same field list; fenced and quoted lists are ignored.
_FIELD_COMMIT = re.compile(
    r"^[ 	]*[-*]?[ 	]*Commit:[ 	]*`?(?P<sha>[0-9a-fA-F]{7,40})`?[ 	]*$",
    re.IGNORECASE | re.MULTILINE,
)
_FIELD_VETO = re.compile(
    r"^[ 	]*[-*]?[ 	]*Verdict:[ 	]*`?(?P<verdict>FIX-NEEDED|BLOCKED)`?[ 	]*$",
    re.IGNORECASE | re.MULTILINE,
)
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
_AGENT_MODEL_LABEL = re.compile(r"^agent-model:(.+)$", re.IGNORECASE)
_AGENT_LABEL = re.compile(r"^agent:(.+)$", re.IGNORECASE)
_MODEL_TRAILER = re.compile(r"^Model:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_AGENT_ID_TRAILER = re.compile(r"^Agent-Id:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
#: Authoring-session trailers on commits (#5692, RM#3515): only these sessions are
#: excluded from reviewing a pull; provider family and model string are not.
_COMMIT_SESSION_TRAILER = re.compile(
    r"^[ \t>*+\-]*(?:Agent|Claude)-Session[*_`]*:[ \t*_`]*(?P<session>\S+)",
    re.IGNORECASE | re.MULTILINE,
)
_REVIEW_SESSION_DECL = re.compile(
    r"^[ \t>*+\-]*(?:(?:Reviewer[ \t]+|Agent-|Claude-))?Session[*_`]*:[ \t*_`]*(?P<session>\S+)",
    re.IGNORECASE | re.MULTILINE,
)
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
    reviewer_sessions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PullContributor:
    """One lane that authored a non-merge commit on a pull request (#5336)."""

    login: str = ""
    model: str = ""
    session: str = ""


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
    ``agent:claude`` is Anthropic, an unrecognised slug resolves to nothing. Tokens are read
    from the one model-family registry (#5666), so a new family is added there once.
    """
    tokens = _author_token_table(_REGISTRY_PATH)
    for token in re.split(r"[^a-z0-9]+", normalize_model_token(author_model)):
        family = tokens.get(token)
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


def author_model_from_commit_messages(messages: Sequence[str]) -> str:
    for message in reversed(messages):
        for pattern in (_MODEL_TRAILER, _AGENT_ID_TRAILER):
            match = pattern.search(message)
            if match:
                return match.group(1).strip()
    return ""


def _normalize_session(value: str) -> str:
    return value.strip().strip("*_`.,;").casefold()


def review_sessions(body: str) -> frozenset[str]:
    """Session ids a review declares (#5692); fenced and quoted text declares nothing.

    Pre: ``body`` is a ``str``. Raises ``TypeError`` otherwise (fail closed).
    """
    if not isinstance(body, str):
        raise TypeError("review body must be a str")
    visible = _QUOTED_LINE.sub("", _FENCED_BLOCK.sub("", body))
    return frozenset(s for s in (_normalize_session(v) for v in _REVIEW_SESSION_DECL.findall(visible)) if s)


def author_sessions_from_commit_messages(messages: Sequence[str]) -> frozenset[str]:
    """Authoring sessions named by ``Agent-Session``/``Claude-Session`` trailers (#5692).

    Pre: ``messages`` is a sequence of commit-message strings. Raises
    ``TypeError`` for a bare string or a non-string entry (fail closed).
    """
    if isinstance(messages, (str, bytes)) or not isinstance(messages, Sequence):
        raise TypeError("commit messages must be a sequence of strings")
    sessions: set[str] = set()
    for message in messages:
        if not isinstance(message, str):
            raise TypeError("commit message must be a str")
        sessions.update(_normalize_session(v) for v in _COMMIT_SESSION_TRAILER.findall(message))
    return frozenset(s for s in sessions if s)


def _sessions_from_commit_message(message: str) -> tuple[str, ...]:
    sessions: list[str] = []
    for value in _COMMIT_SESSION_TRAILER.findall(message):
        normalized = _normalize_session(value)
        if normalized and normalized not in sessions:
            sessions.append(normalized)
    return tuple(sessions)


def _session_from_commit_message(message: str) -> str:
    sessions = _sessions_from_commit_message(message)
    return sessions[0] if sessions else ""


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
    seen: set[tuple[str, str, str]] = set()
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
        if not normalize_model_token(login) and not normalize_model_token(model):
            raise ValueError("commit row names neither an author login nor a model")
        for session in _sessions_from_commit_message(message) or ("",):
            key = (normalize_model_token(login), normalize_model_token(model), session)
            if key in seen:
                continue
            seen.add(key)
            contributors.append(PullContributor(login=login, model=model, session=session))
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

    Retained for the review-arm hub (#5336), whose contributor rule the #5692
    merge-guard slice does not change. Post: True for any shared axis; an
    identity naming no family matches only on login or identical model token.
    """
    if contributor.login and normalize_model_token(row.reviewer_login) == normalize_model_token(contributor.login):
        return True
    if contributor.model and row.reviewer_model and not models_are_independent(contributor.model, row.reviewer_model):
        return True
    return bool(
        _identity_families(row.reviewer_login, row.reviewer_model)
        & _identity_families(contributor.login, contributor.model)
    )


def reviewer_is_excluded_author(
    row: IndependentHeadReview,
    contributor: PullContributor,
    *,
    author_login: str = "",
) -> bool:
    """Whether the #5692 merge-guard rule excludes ``row`` for ``contributor``.

    Post: True only on a shared posting login (the contributor's or the pull
    author's) or a shared authoring session. Model string and provider family
    never exclude. Raises ``TypeError`` for wrong-typed arguments.
    """
    if not isinstance(row, IndependentHeadReview):
        raise TypeError("row must be an IndependentHeadReview")
    if not isinstance(contributor, PullContributor):
        raise TypeError("contributor must be a PullContributor")
    if not isinstance(author_login, str):
        raise TypeError("author_login must be a str")
    reviewer = normalize_model_token(row.reviewer_login)
    if reviewer and (
        (contributor.login and reviewer == normalize_model_token(contributor.login))
        or (author_login and reviewer == normalize_model_token(author_login))
    ):
        return True
    author_session = _normalize_session(contributor.session) if contributor.session else ""
    if not author_session:
        return False
    declared: set[str] = set()
    for value in row.reviewer_sessions:
        if not isinstance(value, str):
            raise TypeError("reviewer_sessions entries must be strings")
        normalized = _normalize_session(value)
        if normalized:
            declared.add(normalized)
    return author_session in declared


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
    if not source_id and not source_snippet:
        return row
    return IndependentHeadReview(
        verdict=row.verdict,
        head_sha=row.head_sha,
        reviewer_model=row.reviewer_model,
        created_at=row.created_at,
        html_url=row.html_url,
        reviewer_login=row.reviewer_login,
        source_id=source_id or row.source_id,
        source_snippet=source_snippet or row.source_snippet,
        reviewer_sessions=row.reviewer_sessions,
    )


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
        verdict, head_sha = paired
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
        reviewer_sessions=review_sessions(body),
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
            reviewer_sessions=review_sessions(body),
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
        reviewer_sessions=review_sessions(body),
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
    text = _QUOTED_LINE.sub("", _FENCED_BLOCK.sub("", str(item.get("body") or "")))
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
        reviewer_sessions=review_sessions(str(item.get("body") or "")),
    )


# A metadata key may contain spaces, hyphens, or underscores (``Reviewer model``,
# ``Review-Pass``, ``reviewer_model``). Those fields stay inside the list (#4897).
_FIELD_META = re.compile(
    r"^[ \t]*[-*]?[ \t]*[A-Za-z][A-Za-z0-9]*(?:[ \t_-][A-Za-z0-9]+)*[ \t]*:",
    re.MULTILINE,
)


def _paired_field_veto(segment: str) -> tuple[str, str] | None:
    """First same-list ``Commit`` and blocking ``Verdict``, ignoring fences and quotes (#4887).

    Pre: ``segment`` is one marker block; fenced and quoted text is discarded before pairing.
    Post: ``(verdict, sha)`` when that list contains both a commit SHA and a blocking verdict,
    in either order. Metadata keys stay inside the list. A non-metadata line ends it, and a
    later commit does not borrow an earlier list's verdict.
    """
    visible = _QUOTED_LINE.sub("", _FENCED_BLOCK.sub("", segment))
    commit = ""
    verdict = ""
    for line in visible.splitlines():
        commit_match = _FIELD_COMMIT.match(line)
        if commit_match:
            if commit and verdict:
                return verdict, commit
            sha = commit_match.group("sha")
            # Verdict may be listed before Commit in the same field list (#4897).
            if verdict and not commit:
                commit = sha
                continue
            commit = sha
            verdict = ""
            continue
        veto_match = _FIELD_VETO.match(line)
        if veto_match:
            if not verdict:
                verdict = veto_match.group("verdict").upper()
            continue
        if not line.strip() or _FIELD_META.match(line):
            continue
        if commit and verdict:
            return verdict, commit
        commit = ""
        verdict = ""
    return (verdict, commit) if commit and verdict else None


def _parse_published_verdict(
    item: Mapping[str, Any], *, created_at: str, pr_number: int | None = None, staff_result: bool = False
) -> IndependentHeadReview | None:
    """Verdict row from a comment or review, honoured only for an authenticated fleet publisher.

    Trusted publishers contribute every verdict. Veto-only publishers contribute objections
    and their own retractions, never approvals.
    With ``staff_result`` an unmarked ``STAFF_RESULT`` line is read as a fallback (#4884).
    """
    login = comment_author_login(item)
    trusted = is_trusted_independent_reviewer_comment(item)
    if not trusted and login.lower() not in VETO_ONLY_PUBLISHER_LOGINS:
        return None
    body = str(item.get("body") or "")
    html_url = str(item.get("html_url") or "")
    source_id = str(item.get("id") or item.get("node_id") or "")
    parsed = parse_independent_review_comment(body, created_at=created_at, html_url=html_url, reviewer_login=login)
    commit_id = str(item.get("commit_id") or "").strip()
    if parsed is not None and commit_id and not head_sha_matches(parsed.head_sha, commit_id):
        return None
    if parsed is None and staff_result:
        parsed = parse_staff_result_comment(
            body, pr_number=pr_number, created_at=created_at, html_url=html_url, reviewer_login=login
        )
    if parsed is not None and commit_id and not head_sha_matches(parsed.head_sha, commit_id):
        return None
    if parsed is None or (not trusted and parsed.verdict not in VETO_VERDICTS | {WITHDRAWN_VERDICT}):
        return None
    snippet = _line_snippet(body, body.rfind(parsed.head_sha[:7]) if parsed.head_sha else 0)
    return _with_source(parsed, source_id=source_id, source_snippet=snippet)


def parse_issue_comments(
    comments: Sequence[Mapping[str, Any]], *, pr_number: int | None = None
) -> list[IndependentHeadReview]:
    rows: list[IndependentHeadReview] = []
    for item in comments:
        parsed = _parse_published_verdict(
            item, created_at=str(item.get("created_at") or ""), pr_number=pr_number, staff_result=True
        )
        if parsed is not None:
            rows.append(parsed)
    return rows


def verdict_is_independent(
    row: IndependentHeadReview,
    author_model: str,
    *,
    contributors: Sequence[PullContributor] = (),
    author_login: str = "",
) -> bool:
    """Whether a verdict row stands independent of every lane that wrote the PR (#5692).

    Excluded only: a reviewer matching a contributor by login or authoring
    session (:func:`reviewer_is_excluded_author`), and the pull author's own
    posting account (``author_login``). A shared model string or provider
    family no longer disqualifies (partial backport of RM#3515).
    A row with a declared model token is identified. A model-less row falls
    back to the authenticated App-login family (#4804): it counts only when
    that family provably differs from the author's, so unnamed/ambiguous
    rows stay inert.
    ``author_model`` is retained for call-site compatibility and no longer
    decides independence. Raises ``TypeError`` for wrong-typed arguments.
    """
    if not isinstance(row, IndependentHeadReview):
        raise TypeError("row must be an IndependentHeadReview")
    if not isinstance(author_model, str):
        raise TypeError("author_model must be a str")
    if not isinstance(author_login, str):
        raise TypeError("author_login must be a str")
    if isinstance(contributors, (str, bytes)) or not isinstance(contributors, Sequence):
        raise TypeError("contributors must be a sequence of PullContributor")
    if any(reviewer_is_excluded_author(row, contributor, author_login=author_login) for contributor in contributors):
        return False
    if author_login and normalize_model_token(row.reviewer_login) == normalize_model_token(author_login):
        return False
    if normalize_model_token(row.reviewer_model):
        return True
    reviewer_family = reviewer_login_family(row.reviewer_login)
    author_family = author_provider_family(author_model)
    return bool(reviewer_family and author_family and reviewer_family != author_family)


def non_author_pass_for_unknown_author(
    row: IndependentHeadReview,
    author_login: str,
    *,
    contributors: Sequence[PullContributor] = (),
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
    A commit contributor is never a non-author (#5336).
    """
    if not isinstance(row, IndependentHeadReview):
        raise TypeError("row must be an IndependentHeadReview")
    if not isinstance(author_login, str):
        raise TypeError("author_login must be a str")
    if any(reviewer_is_excluded_author(row, contributor, author_login=author_login) for contributor in contributors):
        return False
    if row.verdict != ACCEPT_VERDICT:
        return False
    reviewer = normalize_model_token(row.reviewer_login)
    author = normalize_model_token(author_login)
    return bool(reviewer_login_family(reviewer)) and bool(author) and reviewer != author


def parse_github_reviews(reviews: Sequence[Mapping[str, Any]]) -> list[IndependentHeadReview]:
    """Verdict rows from GitHub PR review objects (the REST ``/pulls/{pr}/reviews`` shape).

    A CHANGES_REQUESTED submission is a formal objection bound to its commit whatever
    its body says: the dashboard publishes its own FIX-NEEDED verdict as a
    REQUEST_CHANGES review, so a comment-only read never sees it (#4782). COMMENTED
    contributes only marker verdicts from trusted publishers, the same rule as issue
    comments (#4323). An APPROVED submission adds the markerless verdict line too,
    because the lane's own approval click already pins the commit it judged (#4954).
    DISMISSED says nothing about an objection.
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
            reviewer_model = _matched_reviewer_model(model_match) or comment_author_login(item)
            source_id = str(item.get("id") or item.get("node_id") or "")
            rows.append(
                IndependentHeadReview(
                    verdict="FIX-NEEDED",
                    head_sha=head_sha,
                    reviewer_model=reviewer_model,
                    created_at=created_at,
                    html_url=html_url,
                    reviewer_login=comment_author_login(item),
                    source_id=source_id,
                    source_snippet=_line_snippet(body, 0) or "CHANGES_REQUESTED",
                    reviewer_sessions=review_sessions(body),
                )
            )
            continue
        if state not in {"COMMENTED", "APPROVED"}:
            continue
        parsed = _parse_published_verdict(item, created_at=created_at)
        if parsed is None and state == "APPROVED":
            parsed = _unmarked_approval_verdict(item, created_at=created_at, html_url=html_url)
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
    """
    latest: dict[tuple[str, str], datetime] = {}
    for row in reviews:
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
    makes a later approval the reviewer's last word.
    """
    stamps: dict[str, datetime] = {}
    for row in reviews:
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
) -> list[IndependentHeadReview]:
    """PASS rows at ``head_sha`` that count as independent verdicts (latest-winner rules aside)."""
    if author_model:
        return [
            row
            for row in reviews
            if row.verdict == ACCEPT_VERDICT
            and verdict_is_independent(row, author_model, contributors=contributors, author_login=author_login)
            and head_sha_matches(row.head_sha, head_sha)
        ]
    return [
        row
        for row in reviews
        if head_sha_matches(row.head_sha, head_sha)
        and non_author_pass_for_unknown_author(row, author_login, contributors=contributors)
    ]


def independent_passes_at_head(
    reviews: Sequence[IndependentHeadReview],
    *,
    head_sha: str,
    author_model: str,
    author_login: str = "",
    contributors: Sequence[PullContributor] = (),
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
) -> tuple[str | None, str]:
    """The verdict governing ``head_sha`` (a standing objection outranks a later PASS), or (None, detail)."""
    row, detail = latest_independent_verdict_record_at_head(
        reviews,
        head_sha=head_sha,
        author_model=author_model,
        author_login=author_login,
        contributors=contributors,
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
) -> bool:
    """Whether ``row`` is an independent re-review able to clear an abort barrier (#4992).

    Mirrors :func:`latest_independent_verdict_record_at_head`; with no author model only a
    fleet App PASS other than the author's own binds (#4954).
    """
    if author_model:
        return verdict_is_independent(row, author_model, contributors=contributors, author_login=author_login)
    return non_author_pass_for_unknown_author(row, author_login, contributors=contributors)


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
) -> list[str]:
    """Signal 5: independent exact-head verdicts at the current head gate arm and merge.

    ``known_shas`` names the heads this PR has actually had (its current head plus
    the SHAs recorded on its commits). When supplied, an independent FIX-NEEDED
    pinned to a SHA outside that set holds the PR instead of vanishing as if it
    were a stale verdict retired by a push. With no declared author model the gate
    used to hold any head unreadably; now a PASS published by a fleet App login
    other than the author's own binds it, and only that fallback clears it (#4954).
    ``contributors`` names every lane that wrote a commit on the branch, so a verdict
    filed by any of them is never independent (#5336).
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
