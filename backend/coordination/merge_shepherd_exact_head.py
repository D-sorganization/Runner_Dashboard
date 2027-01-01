"""Exact-head independent review PASS gating for merge shepherd arming (Part of #4249)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from coordination.merge_shepherd_holds import MERGE_SHEPHERD_HOLD_LABELS, normalize_hold_label
from head_sha import FULL_SHA_CHARS, HEAD_MAX_CHARS, MARKER_VERDICT, REVIEW_PIN, VETO_PIN, head_sha_or_empty

DEFAULT_REVIEW_PASS_TTL_HOURS = 72

#: Reviewer outcomes that settle a head: an approval, or an objection naming a defect.
#:
#: ``escalate`` is deliberately absent. It is what a reviewer emits when the review never
#: ran — RD #4821 replayed three of them, each ending in a DNS or connectivity failure and
#: stating "no code findings established" — so it carries no judgement about the head.
#: Recording it as a veto let the merge guard dequeue PRs nobody had rejected, and because
#: the hub relay is not an independent provider its row was the only one the ledger held,
#: which made the fabricated rejection stick.
DETERMINED_VERDICTS = frozenset({"approve", "changes"})


@dataclass(frozen=True)
class HeadReviewPass:
    pr: int
    head_sha: str
    verdict: str
    recorded_at: str
    reviewer_model: str = ""
    reviewer_login: str = ""
    #: Executing provider from the run store; family provenance for the WP7 quorum (#5043).
    reviewer_provider: str = ""


HoldReasonFn = Callable[[str, int], str]


def head_sha_matches(recorded: str, head: str, *, known_shas: Sequence[str] = ()) -> bool:
    """Match validated object IDs or an unambiguous prefix. Invalid evidence cannot bind a review."""
    rec, act = head_sha_or_empty(recorded), head_sha_or_empty(head)
    if not rec or not act:
        return False
    full_widths = (FULL_SHA_CHARS, HEAD_MAX_CHARS)
    if rec == act and len(act) in full_widths:
        return True
    shorter, longer = sorted((rec, act), key=len)
    if not longer.startswith(shorter):
        return False
    pool = {head_sha_or_empty(sha) for sha in known_shas}
    pool.update((rec, act))
    full_shas = {sha for sha in pool if len(sha) in full_widths}
    if not full_shas:
        return True
    matches = [sha for sha in full_shas if sha.startswith(shorter)]
    return len(matches) == 1 and matches[0].startswith(longer)


def _parse_recorded_at(stamp: str) -> datetime | None:
    text = stamp.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _validate_freshness_args(*, now: datetime, ttl_hours: int) -> None:
    """Pre: ``ttl_hours`` is an int >= 1 (never a bool) and ``now`` is timezone-aware (#5100)."""
    if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, int) or ttl_hours < 1:
        raise ValueError(f"ttl_hours must be an int >= 1, got {ttl_hours!r}")
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise ValueError("now must be timezone-aware")


def parse_fresh_recorded_at(
    recorded_at: str,
    *,
    now: datetime,
    ttl_hours: int,
    max_future_skew: timedelta = timedelta(minutes=5),
) -> datetime | None:
    """Parsed UTC stamp when it is fresh for ``now``/``ttl_hours``, else ``None``.

    Pre: ``ttl_hours`` is an int >= 1 and ``now`` is timezone-aware; violations raise
    ``ValueError`` instead of being silently clamped (#5100).
    Post: ``None`` for an unparseable stamp, one older than ``ttl_hours`` (exactly
    ``ttl_hours`` is still fresh) or one more than ``max_future_skew`` ahead of ``now``
    (clock skew is rejected, not trusted); otherwise the aware UTC timestamp.
    """
    _validate_freshness_args(now=now, ttl_hours=ttl_hours)
    recorded = _parse_recorded_at(recorded_at)
    if recorded is None:
        return None
    age = now - recorded
    if age < -max_future_skew or age > timedelta(hours=ttl_hours):
        return None
    return recorded


def _login_key(login: str) -> str:
    """Identity of a known fleet App or the hub relay, in REST or GraphQL form; "" otherwise.

    Pre: ``login`` is any comment author. Post: only a login that
    :func:`_authenticated_field_veto_publisher` trusts yields a key, so an arbitrary
    account named like a bot's bare GraphQL form can neither retract nor be retracted (#4903).
    """
    if not _authenticated_field_veto_publisher(login):
        return ""
    return login.strip().lower().removesuffix("[bot]")


def _retired_reviewer_models(rows: Sequence[HeadReviewPass]) -> set[str]:
    """Identities whose every objection is cleared by a later retraction from the same login.

    MIRRORED CONTRACT of ``shared_scripts.independent_exact_head_review.withdrawn_reviewer_models``:
    an unnamed or undated retraction retires nothing, and one recorded *before* the
    reviewer's own veto never clears that veto (#4782). A retraction also clears a veto
    only when both were authored by the same login (#4903): the model token is free text
    in the comment body, so it cannot authenticate who may withdraw.
    """
    withdrawals: dict[str, list[tuple[str, datetime]]] = {}
    for row in rows:
        login = _login_key(row.reviewer_login)
        stamp = _parse_recorded_at(row.recorded_at)
        if row.verdict != "withdraw" or not row.reviewer_model or not login or stamp is None:
            continue
        withdrawals.setdefault(row.reviewer_model.strip().lower(), []).append((login, stamp))
    retired = set(withdrawals)
    for row in rows:
        if row.verdict in {"approve", "withdraw"}:
            continue
        model = row.reviewer_model.strip().lower()
        if model not in retired:
            continue
        veto_stamp = _parse_recorded_at(row.recorded_at)
        veto_login = _login_key(row.reviewer_login)
        if veto_stamp is None or not veto_login:
            retired.discard(model)
        elif not any(login == veto_login and stamp > veto_stamp for login, stamp in withdrawals[model]):
            retired.discard(model)
    return retired


def utc_stamp(value: str) -> str:
    """Return ``value`` as a second-precision UTC ``Z`` stamp, or ``""`` when unparseable.

    Pre: ``value`` is ISO-8601 with an explicit offset, or empty.
    Post: GraphQL timeline stamps pass through unchanged; a run-store ``+02:00`` row is
    rebased so text order matches real order against those stamps. Sub-second precision is
    dropped, so a verdict that lands fractions after an event reads as "not later" and the
    event keeps its hold (#4831).
    """
    parsed = _parse_recorded_at(value)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ") if parsed is not None else ""


def governing_pass_at_head(
    passes: Sequence[HeadReviewPass],
    *,
    pr: int,
    head_sha: str,
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
) -> tuple[HeadReviewPass | None, str]:
    """Return the fresh approve that governs ``head_sha``, else ``None`` with the reason.

    Pre: ``passes`` are verdict rows already filtered for reviewer independence.
    Post: the row is returned only with detail ``"exact_head_pass"``. A reject recorded
    against this head holds it until the head moves, so a later approve cannot retire it by
    arriving second; only that reviewer's own withdrawal clears it, and only one recorded
    after the objection (#4778, #4782).
    """
    known_shas = tuple(row.head_sha for row in passes)
    at_head = [
        row for row in passes if row.pr == pr and head_sha_matches(row.head_sha, head_sha, known_shas=known_shas)
    ]
    if not at_head:
        return None, "missing_pass_at_head"
    withdrawn = _retired_reviewer_models(at_head)
    vetoed = [
        row
        for row in at_head
        if row.verdict not in {"approve", "withdraw"} and row.reviewer_model.strip().lower() not in withdrawn
    ]
    if vetoed:
        return None, "rejected_at_head"
    approved = [row for row in at_head if row.verdict == "approve"]
    if not approved:
        return None, "missing_pass_at_head"
    dated = [(row, _parse_recorded_at(row.recorded_at)) for row in approved]
    if any(stamp is None for _, stamp in dated):
        return None, "pass_timestamp_unparseable"
    winner, recorded = max(dated, key=lambda item: item[1] or datetime.min.replace(tzinfo=UTC))
    if recorded is None:
        return None, "pass_timestamp_unparseable"
    clock = now if now is not None else datetime.now(tz=UTC)
    if parse_fresh_recorded_at(winner.recorded_at, now=clock, ttl_hours=ttl_hours) is None:
        return None, "stale_unverified"
    return winner, "exact_head_pass"


def pass_at_head(
    passes: Sequence[HeadReviewPass],
    *,
    pr: int,
    head_sha: str,
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
) -> tuple[bool, str]:
    """Whether the governing verdict at ``head_sha`` is a fresh approve."""
    row, detail = governing_pass_at_head(
        passes,
        pr=pr,
        head_sha=head_sha,
        now=now,
        ttl_hours=ttl_hours,
    )
    return row is not None, detail


def superseding_pass_stamp(
    passes: Sequence[HeadReviewPass],
    *,
    pr: int,
    head_sha: str,
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
) -> str:
    """Sortable UTC stamp of the fresh independent approve at ``head_sha``, ``""`` when none.

    Post: a missing, vetoed, undated or expired approve all yield ``""``, so a caller can
    never read an unverdicted head as a release of an earlier event (#4831).
    """
    row, _ = governing_pass_at_head(passes, pr=pr, head_sha=head_sha, now=now, ttl_hours=ttl_hours)
    return utc_stamp(row.recorded_at) if row is not None else ""


def latest_approve_stamp(
    passes: Sequence[HeadReviewPass],
    *,
    pr: int,
    head_sha: str,
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
) -> str:
    """UTC stamp of the newest fresh approve at ``head_sha``, even when a veto also binds.

    Pre: ``passes`` are already filtered for reviewer independence.
    Post: ``""`` when no approve at this head is dated and inside the TTL. A standing
    reject does not blank the stamp: :func:`pass_at_head` still refuses the arm, but a
    dequeue comparison can see that the approve postdates the removal (#4831). An
    undated approve yields ``""``, the same fail-closed rule as :func:`governing_pass_at_head`.
    """
    known_shas = tuple(row.head_sha for row in passes)
    approved = [
        row
        for row in passes
        if row.pr == pr and row.verdict == "approve" and head_sha_matches(row.head_sha, head_sha, known_shas=known_shas)
    ]
    if not approved:
        return ""
    dated = [(row, _parse_recorded_at(row.recorded_at)) for row in approved]
    if any(stamp is None for _, stamp in dated):
        return ""
    winner, recorded = max(dated, key=lambda item: item[1] or datetime.min.replace(tzinfo=UTC))
    if recorded is None:
        return ""
    clock = now if now is not None else datetime.now(tz=UTC)
    if clock - recorded > timedelta(hours=max(1, ttl_hours)):
        return ""
    return utc_stamp(winner.recorded_at)


def _provider_family(provider: str) -> str:
    from staff.review import PROVIDER_FAMILY

    value = provider.strip().lower()
    known = {*PROVIDER_FAMILY.values(), "deepseek", "fleet", "muse"}
    return PROVIDER_FAMILY.get(value, value if value in known else "")


#: Harnesses that route to many vendors, so a provider/login token alone names no family.
_MULTI_VENDOR_ROUTERS = frozenset(
    {
        "ollama",
        "opencode",
        "openrouter",
        "openrouter-cli",
        "openrouter_cli",
        "cursor",
        "cursor-agent",
        "cline",
        "agy",
        "fleet",
    }
)

#: Family tokens that name no single vendor and never attribute a reviewer or author.
_UNATTRIBUTABLE_FAMILIES = frozenset({"", "fleet"})

_MODEL_FAMILY_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("claude-", "anthropic"), "anthropic"),
    (("gpt-", "o1-", "o3-", "o4-", "codex-", "openai"), "openai"),
    (("gemini-", "gemma-", "google"), "google"),
    (("grok-", "x-ai", "xai"), "xai"),
    (("qwen", "alibaba"), "alibaba"),
    (("deepseek",), "deepseek"),
    (("kimi-", "moonshot"), "moonshot"),
    (("glm-", "z-ai", "zhipu"), "zhipu"),
    (("nemotron", "nvidia"), "nvidia"),
    (("llama-", "meta-llama", "muse-"), "meta"),
    (("mistral", "mixtral", "codestral"), "mistral"),
    (("muse-",), "muse"),
)


def _strip_unattributable(family: str) -> str:
    return "" if family in _UNATTRIBUTABLE_FAMILIES else family


def _token_model_family(token: str) -> str:
    """Vendor family named by a model slug token, ``""`` when the token is generic."""
    for prefixes, family in _MODEL_FAMILY_PREFIXES:
        if token.startswith(prefixes):
            return family
    return ""


def _model_family(model: str) -> str:
    """Vendor family of a model slug, resolving routing prefixes and failing closed on conflict.

    Pre: ``model`` is free text from a run record or commit trailer. Post: ``"anthropic"``
    for ``claude-*`` and ``anthropic/claude-*``, ``"openai"`` for ``gpt-*``/``o3-*``/``codex-*``,
    and so on; ``""`` for an empty/generic slug (``m``, ``auto``, ``default``) or when the
    ``vendor/`` prefix and the model leaf name different attributable vendors (#5100).
    """
    slug = str(model or "").strip().lower()
    if not slug:
        return ""
    prefix = ""
    if "/" in slug:
        prefix, leaf = slug.split("/", 1)[0], slug.rsplit("/", 1)[-1]
    else:
        leaf = slug
    leaf = leaf.split(":", 1)[0].strip()
    prefix_family = ""
    if prefix:
        prefix_family = _strip_unattributable(_token_model_family(prefix) or _provider_family(prefix))
        if prefix in _MULTI_VENDOR_ROUTERS:
            prefix_family = ""
    leaf_family = _token_model_family(leaf)
    if prefix_family and leaf_family and prefix_family != leaf_family:
        return ""
    return prefix_family or leaf_family


def resolve_actor_family(provider: str, model: str = "", login: str = "") -> str:
    """Single vendor family for an actor from every provenance channel, or ``""``.

    Pre: channels come from one actor (run-store provider, model slug, App login).
    Post: each channel is evaluated independently; router tokens (``fleet``, ``ollama``,
    ``cursor-agent`` ...) name no vendor by themselves and defer to the model slug, while
    two attributable channels that disagree fail closed (#5100). A shared ``fleet`` App
    login still contributes the vendor its login authenticates.
    """
    provider_raw = str(provider or "").strip().lower()
    provider_family = "" if provider_raw in _MULTI_VENDOR_ROUTERS else _provider_family(provider_raw)
    login_raw = str(_login_provider(login) or "").strip().lower()
    login_family = "" if login_raw in _MULTI_VENDOR_ROUTERS else _provider_family(login_raw)
    model_family = _model_family(model)
    provider_family = _strip_unattributable(provider_family)
    login_family = _strip_unattributable(login_family)
    model_family = _strip_unattributable(model_family)
    distinct = {family for family in (provider_family, login_family, model_family) if family}
    if len(distinct) > 1:
        return ""
    if (provider_raw in _MULTI_VENDOR_ROUTERS or login_raw in _MULTI_VENDOR_ROUTERS) and not (
        provider_family or login_family
    ):
        return model_family
    return next(iter(distinct)) if len(distinct) == 1 else ""


def resolve_author_family(author_provider: str, author_model: str = "", author_login: str = "") -> str:
    """Vendor family of the PR author, with an explicit operator sentinel for humans.

    Post: ``"human"`` only when ``author_provider`` is the trusted ``human_verified``
    sentinel (never inferred from a GitHub login); otherwise the same joint resolution as
    :func:`resolve_actor_family`, so an unverified human login or shared App fails closed.
    """
    if str(author_provider or "").strip().lower() == "human_verified":
        return "human"
    return resolve_actor_family(author_provider, author_model, author_login)


_HUB_RELAY_STEM = "d-sorg-runner-dashboard"


def _authenticated_field_veto_publisher(login: str) -> bool:
    """Whether this login may file a field-form veto on the comment surface.

    Pre: ``login`` is the author in REST (``name[bot]``) or GraphQL (bare name) form.
    Post: true for a provider App, the shared fleet App, or the hub relay. The hub names
    no provider, so :func:`_login_provider` is empty, but admission trusts that App and a
    veto it relays must dequeue (RD #4897). A human login is false. This does not make
    the hub an independent approver.
    """
    if _login_provider(login):
        return True
    return login.strip().lower().removesuffix("[bot]") == _HUB_RELAY_STEM


def _login_provider(login: str) -> str:
    """Provider provenance of a fleet App account, in either API shape.

    Only known authenticated fleet App logins carry provider provenance. GitHub
    renders one bot account as ``name[bot]`` on REST and bare ``name`` on GraphQL,
    and the shepherd reads its verdict surfaces through GraphQL, so both forms
    must resolve: a bare login named no provider, every independent approval at
    RD#4807's head failed the independence test, and the #4678 hold outlived the
    PASS that was supposed to supersede it (#4831).
    """
    stem = login.strip().lower().removesuffix("[bot]")
    if stem == "d-sorggeneralagent":
        return "fleet"
    match = re.fullmatch(r"d-sorg(codex|claude|gemini|agy|cursor|deepseek)agent", stem)
    return {"agy": "antigravity", "cursor": "cursor-agent"}.get(match[1], match[1]) if match else ""


def _independent(reviewer: str, author: str) -> bool:
    """Whether ``reviewer`` names a vendor family independent of ``author``'s.

    Post: false when either side is unattributable (``""`` or the shared ``fleet``
    App family), so a fleet bot can veto but never approve as independent (#5147).
    """
    reviewer_family = _strip_unattributable(_provider_family(reviewer))
    author_family = _strip_unattributable(_provider_family(author))
    return bool(reviewer_family and author_family and reviewer_family != author_family)


def _validate_collect_args(pr: int, author_login: str) -> None:
    """Pre: ``pr`` is an int >= 1 (never a bool) and ``author_login`` is a str (#5657)."""
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
        raise ValueError(f"pr must be an int >= 1, got {pr!r}")
    if not isinstance(author_login, str):
        raise ValueError(f"author_login must be a str, got {author_login!r}")


def _bare_model_id(value: str) -> str:
    """Model id without provider prefix or routing suffix, lowercased."""
    return value.strip().lower().rsplit("/", 1)[-1].split(":", 1)[0].strip()


def _shared_login_key(login: str) -> bool:
    """Whether ``login`` names a shared App (general fleet or hub relay), not one lane."""
    stem = login.strip().lower().removesuffix("[bot]")
    return stem in {"d-sorggeneralagent", _HUB_RELAY_STEM}


#: Bare tokens that name a vendor family, mirroring
#: ``shared_scripts.independent_exact_head_review._AUTHOR_PROVIDER_TOKENS`` (#5657 review).
_TOKEN_FAMILIES: dict[str, str] = {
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
    "muse": "meta",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _identity_families(login: str, model: str = "", provider: str = "") -> frozenset[str]:
    """Every vendor family an identity names, by login, provider, or any model token.

    Mirrors the guard's ``_identity_families`` union (#5657 review): a login saying
    codex with a claude trailer names both families, so neither side's disagreement
    can launder the other. Router/shared tokens (``fleet``, ``ollama``) name none.
    """
    families: set[str] = set()
    for channel in (_login_provider(login), provider):
        raw = str(channel or "").strip().lower()
        if raw and raw not in _MULTI_VENDOR_ROUTERS:
            family = _strip_unattributable(_provider_family(raw))
            if family:
                families.add(family)
    text = str(model or "")
    if text.strip().lower() != str(login or "").strip().lower():
        family = _strip_unattributable(_model_family(text))
        if family:
            families.add(family)
        for token in _TOKEN_RE.findall(text.lower()):
            token_family = (
                _TOKEN_FAMILIES.get(token)
                or _strip_unattributable(_provider_family(token))
                or _token_model_family(token)
            )
            if token_family:
                families.add(token_family)
    return frozenset(families)


#: Declared-model lines a verdict body carries about its author (#5657 review).
_DECLARED_MODEL_LINE = re.compile(r"^Model:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_DECLARED_AGENT_LINE = re.compile(r"^Agent-Id:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


def _declared_models_from_body(body: str) -> tuple[str, ...]:
    """Every ``Model:``/``Agent-Id:`` value declared in a verdict body, in order."""
    visible = _strip_quoted_text(body)
    found: list[str] = []
    for pattern in (_DECLARED_MODEL_LINE, _DECLARED_AGENT_LINE):
        for match in pattern.finditer(visible):
            value = match.group(1).strip().strip("`*_ ")
            if value and value not in found:
                found.append(value)
    return tuple(found)


def _contributor_login_model(entry: Any) -> tuple[str, str] | None:
    """``(login, model)`` for a contributor mapping/object, or ``None`` when malformed."""
    if isinstance(entry, Mapping):
        login, model = entry.get("login"), entry.get("model")
    else:
        login, model = getattr(entry, "login", None), getattr(entry, "model", None)
    if not isinstance(login, str) or not isinstance(model, str):
        return None
    return login.strip(), model.strip()


def _trusted_approve_publisher(reviewer_login: str, reviewer_provider: str = "") -> bool:
    """Whether the publisher is an authenticated fleet App that may approve (#5659 review).

    Post: true only for a single-vendor fleet provider App login (or a store row's
    single-vendor provider provenance), plus the hub relay, which publishes
    marker comments for other lanes. The veto-only shared general App, multi-vendor
    router logins, and unauthenticated/external logins are never trusted: a
    self-declared model string in their message text cannot authenticate them.
    """
    if reviewer_login.strip().lower().removesuffix("[bot]") == _HUB_RELAY_STEM:
        return True
    provider = _login_provider(reviewer_login) or reviewer_provider.strip().lower()
    return (
        bool(provider)
        and provider != "fleet"
        and provider not in _MULTI_VENDOR_ROUTERS
        and bool(_provider_family(provider))
    )


def _approve_is_independent(
    reviewer_login: str,
    reviewer_model: str,
    author_login: str,
    contributors: Sequence[Any] | None,
    *,
    reviewer_provider: str = "",
    reviewer_extra_models: Sequence[str] = (),
) -> bool:
    """Whether an approve verdict is independent under the contributor-family rule (#5657).

    Pre: ``contributors`` is ``None`` (legacy opener-login rule) or a sequence of
    ``{"login", "model"}`` mappings / login+model objects. Post: with contributors
    supplied, independence is the guard's union rule (#5657 review): the reviewer
    must be attributable and share no login, bare model id, or vendor family with
    any contributor, where each side's families are the *union* of its login,
    provider and every model token it declares — a codex login carrying a claude
    trailer blocks a claude reviewer. A contributor naming no family and only a
    shared-App (or no) login fails closed, as does one whose only model maps to no
    known family; a specific human login with no model stays distinguishable by
    login alone. The reviewer must also be a trusted approve publisher
    (:func:`_trusted_approve_publisher`): external logins and the veto-only
    general App never count on either surface, however their body is worded.
    """
    if contributors is None:
        return _independent(_login_provider(reviewer_login), _login_provider(author_login))
    if isinstance(contributors, (str, bytes)) or not isinstance(contributors, Sequence):
        return False
    entries: list[tuple[str, str]] = []
    for entry in contributors:
        parsed = _contributor_login_model(entry)
        if parsed is None:
            return False
        entries.append(parsed)
    if not entries:
        return False
    if not _trusted_approve_publisher(reviewer_login, reviewer_provider):
        return False
    reviewer_families = _identity_families(reviewer_login, reviewer_model, reviewer_provider)
    for extra in reviewer_extra_models:
        reviewer_families = reviewer_families | _identity_families("", extra)
    if not reviewer_families:
        return False
    reviewer_key = reviewer_login.strip().lower().removesuffix("[bot]")
    reviewer_bares = {
        bare
        for candidate in (reviewer_model, *reviewer_extra_models)
        if candidate.strip().lower() != reviewer_login.strip().lower()
        for bare in [_bare_model_id(candidate)]
        if bare
    }
    for login, model in entries:
        families = _identity_families(login, model)
        if not families and (not login or _shared_login_key(login) or _login_provider(login) in _MULTI_VENDOR_ROUTERS):
            return False
        if reviewer_key and reviewer_key == login.strip().lower().removesuffix("[bot]"):
            return False
        if reviewer_bares and _bare_model_id(model) in reviewer_bares:
            return False
        if families & reviewer_families:
            return False
    return True


def filter_independent_store_passes(
    passes: Sequence[HeadReviewPass],
    *,
    author_login: str = "",
    contributors: Sequence[Any] | None = None,
) -> tuple[HeadReviewPass, ...]:
    """Store-sourced rows with contributor-dependent approves removed (#5657 review).

    Post: with ``contributors`` supplied, an ``approve`` row survives only when its
    reviewer (login, provider, declared model) matches no contributor; verdicts
    other than approve pass through untouched, and ``contributors=None`` keeps the
    legacy merge unchanged.
    """
    if contributors is None:
        return tuple(passes)
    return tuple(
        row
        for row in passes
        if row.verdict != "approve"
        or _approve_is_independent(
            row.reviewer_login,
            row.reviewer_model,
            author_login,
            contributors,
            reviewer_provider=row.reviewer_provider,
        )
    )


def _run_provider(rec: object) -> str:
    """Use the successful executor, rather than the initially requested provider."""
    chain = getattr(rec, "provider_chain", "")
    if chain:
        try:
            attempts = json.loads(chain)
        except (ValueError, TypeError):
            return ""
        if not isinstance(attempts, list) or not attempts or not isinstance(attempts[-1], dict):
            return ""
        last = attempts[-1]
        return str(last.get("provider") or "") if last.get("outcome") == "succeeded" else ""
    return str(getattr(rec, "provider", "") or "")


def _family_quorum_gate(
    passes: Sequence[HeadReviewPass],
    *,
    pr: int,
    head_sha: str,
    author_provider: str,
    author_model: str,
    author_login: str,
    quorum: int,
    now: datetime | None,
    ttl_hours: int,
) -> tuple[bool, str]:
    """Evaluate the WP7 family quorum gate for ``head_sha``.

    The import is function-local on purpose: ``merge_shepherd_family_quorum`` imports the
    pass provenance helpers from this module, so a module-level import here would be circular.
    """
    from coordination.merge_shepherd_family_quorum import family_quorum_at_head

    return family_quorum_at_head(
        passes,
        pr=pr,
        head_sha=head_sha,
        author_provider=author_provider,
        author_model=author_model,
        author_login=author_login,
        quorum=quorum,
        now=now,
        ttl_hours=ttl_hours,
    )


def shepherd_arm_eligibility(
    *,
    review_decision: str | None,
    file_paths: Sequence[str],
    additions: int,
    deletions: int,
    line_cap: int,
    labels: Sequence[str],
    checks_state: str,
    files_complete: bool,
    pr_number: int,
    head_sha: str,
    review_passes: Sequence[HeadReviewPass] = (),
    now: datetime | None = None,
    review_pass_ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
    author_provider: str = "",
    author_model: str = "",
    author_login: str = "",
    family_quorum: int = 1,
) -> tuple[str, str]:
    """Arming requires an exact-head PASS at ``head_sha`` (no docs/tests-only shortcut).

    ``family_quorum >= 2`` additionally requires that many distinct non-author model
    families to approve the exact head (WP7, #5043); the default 1 keeps the single-pass gate.
    An author family that cannot be attributed is reported before any pass is examined
    (#5100), so review dispatches are not spent on an unarmable candidate.
    """
    if isinstance(family_quorum, bool) or not isinstance(family_quorum, int) or family_quorum < 1:
        raise ValueError(f"family_quorum must be an int >= 1, got {family_quorum!r}")
    if str(checks_state).upper() != "SUCCESS":
        return "no_approval", "required_checks_not_green"
    if any(normalize_hold_label(lbl) in MERGE_SHEPHERD_HOLD_LABELS for lbl in labels):
        return "no_approval", "blocked_label"
    if family_quorum >= 2 and not resolve_author_family(author_provider, author_model, author_login):
        return "no_approval", "unknown_author_family"
    if not files_complete:
        return "no_approval", "files_incomplete"
    if not file_paths:
        return "no_approval", "no_changed_files"

    ok, pass_detail = pass_at_head(
        review_passes,
        pr=pr_number,
        head_sha=head_sha,
        now=now,
        ttl_hours=review_pass_ttl_hours,
    )
    if ok:
        decision_label = (
            "review_decision_approved" if str(review_decision or "").upper() == "APPROVED" else "exact_head_verdict"
        )
        if family_quorum >= 2:
            ok, pass_detail = _family_quorum_gate(
                review_passes,
                pr=pr_number,
                head_sha=head_sha,
                author_provider=author_provider,
                author_model=author_model,
                author_login=author_login,
                quorum=family_quorum,
                now=now,
                ttl_hours=review_pass_ttl_hours,
            )
            if not ok:
                return "no_approval", pass_detail
        return "reviewed", f"{decision_label}+{pass_detail}"

    if str(review_decision or "").upper() == "APPROVED":
        return "no_approval", pass_detail

    return "no_approval", pass_detail


def collect_review_passes_from_store(
    store: object, repo: str, *, role: str = "code-reviewer"
) -> tuple[HeadReviewPass, ...]:
    """Build PASS records from succeeded code-reviewer runs with SHA-bound approve lines."""
    from staff.review import parse_review_verdict

    rows: list[HeadReviewPass] = []
    list_runs = getattr(store, "list_runs", None)
    if not callable(list_runs):
        return ()
    runs = list_runs(limit=500)
    authors: dict[int, set[str]] = {}
    for rec in runs:
        rec_role = str(getattr(rec, "role", ""))
        if (
            getattr(rec, "repo", "") != repo
            or rec_role == role
            or rec_role.startswith(("acceptance-review", "code-reviewer"))
        ):
            continue
        pr = getattr(rec, "pr_number", None)
        if pr:
            authors.setdefault(int(pr), set()).add(_provider_family(_run_provider(rec)))
    for rec in runs:
        if getattr(rec, "repo", "") != repo:
            continue
        rec_role = getattr(rec, "role", "")
        if (
            rec_role != role
            and not rec_role.startswith("acceptance-review")
            and not rec_role.startswith("code-reviewer")
        ):
            continue
        if getattr(rec, "status", "") != "succeeded":
            continue
        text = str(getattr(rec, "outcome", "") or getattr(rec, "last_line", "") or "")
        verdict = parse_review_verdict(text)
        if verdict.status != "succeeded":
            verdict = parse_review_verdict(str(getattr(rec, "last_line", "") or ""))
        if verdict.status != "succeeded" or not verdict.pr_number or not verdict.head_sha:
            continue
        if verdict.verdict not in DETERMINED_VERDICTS:
            continue
        mapped = "approve" if verdict.verdict == "approve" else "reject"
        reviewer = _run_provider(rec)
        author_families = authors.get(int(verdict.pr_number), set())
        if mapped == "approve" and (
            len(author_families) != 1 or not all(_independent(reviewer, a) for a in author_families)
        ):
            continue
        if getattr(rec, "pr_number", None) not in (None, verdict.pr_number):
            continue
        rows.append(
            HeadReviewPass(
                pr=int(verdict.pr_number),
                head_sha=verdict.head_sha,
                verdict=mapped,
                recorded_at=str(getattr(rec, "ended_at", "") or getattr(rec, "created_at", "") or ""),
                reviewer_model=str(getattr(rec, "model", "") or ""),
                reviewer_provider=reviewer,
            )
        )
    return tuple(rows)


def _strip_quoted_text(body: str) -> str:
    """Exclude markdown blockquotes, code blocks, and quoted verdict mentions (not prose contractions)."""
    if not body:
        return ""
    # Remove fenced code blocks
    text = re.sub(r"```.*?```", "", body, flags=re.DOTALL)
    # Remove blockquote lines
    text = re.sub(r"(?m)^\s*>.*$", "", text)
    # Remove only quoted/backticked FIX-NEEDED or PASS @sha mentions (not arbitrary apostrophe prose).
    verdict_in_quotes = (
        r"(?<!Verdict:\s)(?<!Verdict: )"
        r'["`][^"\n`]*(?:FIX-NEEDED|PASS)\s*@[0-9a-fA-F]{7,40}[^"\n`]*["`]'
    )
    text = re.sub(verdict_in_quotes, "", text, flags=re.IGNORECASE)
    return text


_HOLD_VERDICT_RE = re.compile(
    rf"(?:Verdict:\s*[`'\"]?|^\s*|Blocking:\s*)({MARKER_VERDICT})\s*@({VETO_PIN})"
    rf"|\*\*[^*\n]*?\b({MARKER_VERDICT})\*\*\s*@({VETO_PIN})",
    re.IGNORECASE | re.MULTILINE,
)

# MIRRORED from shared_scripts.independent_exact_head_review._REVIEWER_MODEL: the deploy
# artifact does not put the repo root (which holds shared_scripts) on sys.path (#4359).
_REVIEWER_MODEL = re.compile(
    r"Independent Exact-Head Acceptance Review\s*\([^)]*/\s*`(?P<model>[^`]+)`",
    re.IGNORECASE,
)


_BANNERLESS_VETO_RE = re.compile(
    r"^[ \t]*\**Acceptance review\b[^\n]*?\b(?:FIX-NEEDED|BLOCKED)\b\**[ \t]*@(?P<sha>[0-9a-fA-F]{7,40})\b",
    re.IGNORECASE | re.MULTILINE,
)


def _bannerless_veto_sha(text: str) -> str:
    """SHA of a blocking ``Acceptance review ... FIX-NEEDED @sha`` line; "" when absent."""
    match = _BANNERLESS_VETO_RE.search(text)
    return match.group("sha") if match else ""


def _reviewer_model_from_body(body: str) -> str:
    """The reviewer model token from the acceptance-review heading; "" when none is named."""
    match = _REVIEWER_MODEL.search(body)
    return match.group("model").strip().lower() if match else ""


def collect_review_passes_from_comments(
    comments: Sequence[Mapping[str, Any]],
    pr: int,
    *,
    author_login: str = "",
    contributors: Sequence[Any] | None = None,
) -> tuple[HeadReviewPass, ...]:
    """Parse PASS records from PR issue comments carrying STAFF_RESULT approve verdicts.

    Marker rows carry the reviewer's own model token, not the publisher's login: every
    dashboard-published verdict shares the ``d-sorg-runner-dashboard[bot]`` login, so a
    retraction keyed to it would silence every independent model at once (#4782).

    When ``contributors`` is supplied, approve independence is judged against the
    commit contributor families instead of the PR opener's login (#5657); ``None``
    keeps the legacy opener-login rule.
    """
    _validate_collect_args(pr, author_login)
    from staff.review import parse_review_verdict

    rows: list[HeadReviewPass] = []
    for c in comments:
        if not isinstance(c, Mapping):
            continue
        reviewer_login = str((c.get("author") or {}).get("login") or "")
        body = str(c.get("body") or "")
        unquoted = _strip_quoted_text(body)
        reviewer_model = reviewer_login
        # This is the publisher's visible comment format, not a STAFF_RESULT line.
        if "Independent Exact-Head Acceptance Review" in unquoted:
            marker_model = _reviewer_model_from_body(unquoted)
            # A field-form veto is the declared verdict and outranks inline prose mentions
            # (#4887). Only an authenticated fleet App may file one on this surface.
            field_sha = _field_form_veto_sha(unquoted)
            if field_sha:
                if _authenticated_field_veto_publisher(reviewer_login):
                    rows.append(
                        HeadReviewPass(
                            pr=pr,
                            head_sha=field_sha,
                            verdict="reject",
                            recorded_at=str(c.get("createdAt") or ""),
                            reviewer_model=marker_model or reviewer_login,
                            reviewer_login=reviewer_login,
                        )
                    )
                continue
            # Bold heading form (#4708): ``**Independent ... — FIX-NEEDED** @sha``.
            match = _HOLD_VERDICT_RE.search(unquoted)
            if match:
                plain = match.group(1) is not None
                verdict_word = (match.group(1) if plain else match.group(3)).upper()
                sha = match.group(2) if plain else match.group(4)
                if verdict_word == "WITHDRAWN":
                    # A retraction only retires that reviewer's veto (#4778). An unnamed
                    # retraction from a provider bot retires nothing (#4782); the veto-only
                    # fleet App files unnamed objections under its login, so match that (#4887).
                    retraction_model = marker_model
                    if not retraction_model and _login_provider(reviewer_login) == "fleet":
                        retraction_model = reviewer_login
                    rows.append(
                        HeadReviewPass(
                            pr=pr,
                            head_sha=sha,
                            verdict="withdraw",
                            recorded_at=str(c.get("createdAt") or ""),
                            reviewer_model=retraction_model,
                            reviewer_login=reviewer_login,
                        )
                    )
                    continue
                reviewer_model = marker_model or reviewer_login
                decision = "approve" if verdict_word == "PASS" else "changes"
                body = f"STAFF_RESULT: review {decision} #{pr} @{sha}"
        elif bannerless_sha := _bannerless_veto_sha(unquoted):
            # Acceptance-review comments without the publisher banner still bind a veto (#4903).
            rows.append(
                HeadReviewPass(
                    pr=pr,
                    head_sha=bannerless_sha,
                    verdict="reject",
                    recorded_at=str(c.get("createdAt") or ""),
                    reviewer_model=reviewer_login,
                    reviewer_login=reviewer_login,
                )
            )
            continue
        verdict = parse_review_verdict(body)
        if verdict.status != "succeeded" or not verdict.head_sha:
            continue
        if verdict.pr_number and int(verdict.pr_number) != pr:
            continue
        if verdict.verdict not in DETERMINED_VERDICTS:
            continue
        mapped = "approve" if verdict.verdict == "approve" else "reject"
        if mapped == "approve" and not _approve_is_independent(
            reviewer_login,
            reviewer_model,
            author_login,
            contributors,
            reviewer_extra_models=_declared_models_from_body(unquoted),
        ):
            continue
        rows.append(
            HeadReviewPass(
                pr=pr,
                head_sha=verdict.head_sha,
                verdict=mapped,
                recorded_at=str(c.get("createdAt") or ""),
                reviewer_model=reviewer_model,
                reviewer_login=reviewer_login,
            )
        )
    return tuple(rows)


# MIRRORED from shared_scripts.independent_exact_head_review._FIELD_COMMIT/_FIELD_VETO/_FIELD_META:
# the deploy artifact does not put shared_scripts on sys.path (#4359). Field-list vetoes
# (``- Commit: <sha>`` / ``- Verdict: FIX-NEEDED``) carry no ``@sha`` token (RM#3152, GM#5994).
# Keep this state machine aligned with ``_paired_field_veto`` (#4897).
_FIELD_COMMIT = re.compile(
    r"^[ 	]*[-*]?[ 	]*Commit:[ 	]*`?(?P<sha>[0-9a-fA-F]{7,40})`?[ 	]*$",
    re.IGNORECASE | re.MULTILINE,
)
_FIELD_VETO = re.compile(
    r"^[ 	]*[-*]?[ 	]*Verdict:[ 	]*`?(?:FIX-NEEDED|BLOCKED)`?[ 	]*$",
    re.IGNORECASE | re.MULTILINE,
)
_FIELD_META = re.compile(
    r"^[ \t]*[-*]?[ \t]*[A-Za-z][A-Za-z0-9]*(?:[ \t_-][A-Za-z0-9]+)*[ \t]*:",
    re.MULTILINE,
)


def _field_form_veto_sha(text: str) -> str:
    """SHA of the first same-list blocking field form, ignoring fences and quotes (#4887).

    Pre: fences and quotes in ``text`` are stripped before pairing.
    Post: the commit SHA when one field list pairs ``Commit`` with ``FIX-NEEDED`` or
    ``BLOCKED`` in either order. Metadata keys with spaces, hyphens, or underscores do
    not split the list. Empty when the list breaks or names no blocking verdict.
    """
    visible = _strip_quoted_text(text)
    commit = ""
    veto = False
    for line in visible.splitlines():
        commit_match = _FIELD_COMMIT.match(line)
        if commit_match:
            if commit and veto:
                return commit
            sha = commit_match.group("sha")
            # Verdict may be listed before Commit in the same field list (#4897).
            if veto and not commit:
                commit = sha
                continue
            commit = sha
            veto = False
            continue
        if _FIELD_VETO.match(line):
            veto = True
            continue
        if not line.strip() or _FIELD_META.match(line):
            continue
        if commit and veto:
            return commit
        commit = ""
        veto = False
    return commit if commit and veto else ""


def _commented_review_is_fix_needed(body: str, commit_sha: str) -> bool:
    """Structured blocking verdicts (FIX-NEEDED or BLOCKED) at ``commit_sha``, not quoted mentions (#4778)."""
    if not body:
        return False
    from staff.review import parse_review_verdict

    unquoted = _strip_quoted_text(body)
    if "Independent Exact-Head Acceptance Review" in unquoted:
        # The field form is the declared verdict; an inline ``@sha`` in prose is narrative (#4887).
        field_sha = _field_form_veto_sha(unquoted)
        if field_sha:
            return head_sha_matches(field_sha, commit_sha)
        match = re.search(
            rf"(?:Verdict:\s*[`'\"]?|^\s*|Blocking:\s*)(?:FIX-NEEDED|BLOCKED)\s*@({VETO_PIN})",
            unquoted,
            re.IGNORECASE | re.MULTILINE,
        )
        if match:
            return head_sha_matches(match.group(1), commit_sha)
    verdict = parse_review_verdict(unquoted)
    if verdict.status == "succeeded" and verdict.verdict == "changes":
        return not verdict.head_sha or head_sha_matches(verdict.head_sha, commit_sha)
    match = re.search(
        rf"(?:Verdict:\s*[`'\"]?|^\s*|Blocking:\s*)(?:FIX-NEEDED|BLOCKED)\s*@({VETO_PIN})",
        unquoted,
        re.IGNORECASE | re.MULTILINE,
    )
    if match:
        return head_sha_matches(match.group(1), commit_sha)
    # After quoted mentions are stripped, a bound FIX-NEEDED @sha is a real verdict (not prose).
    match = re.search(
        rf"\b(?:FIX-NEEDED|BLOCKED)\s*@({VETO_PIN})",
        unquoted,
        re.IGNORECASE,
    )
    if match:
        return head_sha_matches(match.group(1), commit_sha)
    return False


# MIRRORED from shared_scripts.independent_exact_head_review._VERDICT_AT_SHA (#4359).
_MARKER_VERDICT_AT_SHA = re.compile(
    rf"(?P<verdict>{MARKER_VERDICT})\s*@(?P<sha>{VETO_PIN})",
    re.IGNORECASE,
)


# MIRRORED from shared_scripts.independent_exact_head_review._UNMARKED_VERDICT/_UNMARKED_APPROVAL/
# _HEAD_DECLARATION (#4359, #5076, #5192, #5193). The approval line has to open the line, so a generic
# ``LGTM`` or a bare APPROVED click still proves nothing (#4885).
_APPROVED_ANY_VERDICT = re.compile(
    r"^[ \t\-#*]*VERDICT[ \t]*:[ \t*`]*(?P<verdict>APPROVED|APPROVE|PASS|FIX-NEEDED|BLOCKED|WITHDRAWN|REVIEW-ABORTED)"
    r"\b",
    re.IGNORECASE,
)
_APPROVED_VERDICT_AT_SHA = re.compile(
    r"^[ \t\-#*]*VERDICT[ \t]*:[ \t*`]*(?P<verdict>APPROVED|APPROVE|PASS)"
    r"(?:[ \t*`]*\([ \t*`]*(?:APPROVED|APPROVE|PASS)[ \t*`]*\))?"
    rf"[ \t*`.!]*@[ \t`]*(?P<sha>{REVIEW_PIN})",
    re.IGNORECASE,
)
_APPROVED_HEAD_DECLARATION = re.compile(
    r"\bhead(?:[ \t_-]*sha)?"
    r"(?:[ \t:*`\u2014\u2013-]+(?:is(?:[ \t]+still)?|still|unchanged|remains?(?:[ \t]+still)?|re-?review[ \t]+at))?"
    rf"[ \t:*`\u2014\u2013-]*(?P<sha>{REVIEW_PIN})",
    re.IGNORECASE,
)


def _fleet_approved_review_names_head(text: str, commit_sha: str, reviewer_login: str) -> bool:
    """A provider App's APPROVED review that declares the exact head in a WP-1 variant (#5076).

    Pre: ``text`` is the review body with fences and quotations stripped. Post: true only for
    a login that authenticates a provider family (the hub relay and the veto-only fleet App
    name none), when the last line-opening verdict declaration approves, and either its own
    ``@<sha>`` or the body's single ``head <sha>`` declaration is ``commit_sha``. A declaration
    about another commit, two conflicting head declarations, or a later objection is false.
    """
    if _login_provider(reviewer_login) in {"", "fleet"}:
        return False
    line = ""
    match = None
    for candidate in reversed(text.splitlines()):
        match = _APPROVED_ANY_VERDICT.match(candidate)
        if match is not None:
            line = candidate
            break
    if match is None or match.group("verdict").upper() not in {"PASS", "APPROVED", "APPROVE"}:
        return False
    inline = _APPROVED_VERDICT_AT_SHA.match(line)
    if inline is not None:
        return head_sha_matches(inline.group("sha"), commit_sha)
    if "@" in line:  # A malformed inline pin cannot fall back to a prose head.
        return False
    heads = {found.group("sha").lower() for found in _APPROVED_HEAD_DECLARATION.finditer(text)}
    return len(heads) == 1 and head_sha_matches(next(iter(heads)), commit_sha)


def _approved_review_is_explicit_pass(body: str, commit_sha: str, reviewer_login: str = "") -> bool:
    """Whether an APPROVED review body carries the explicit exact-head PASS for its commit.

    Pre: ``commit_sha`` is the review's own commit; ``reviewer_login`` is the review's author.
    Post: true when the last unquoted ``Independent Exact-Head Acceptance Review`` block's
    first verdict is ``PASS@<sha>`` and that SHA is ``commit_sha``, or when a provider App's
    APPROVED review declares the same head in one of the WP-1 approval variants
    (:func:`_fleet_approved_review_names_head`, #5076). A plain GitHub approval, a bare
    ``PASS@`` without the marker, a quoted verdict or a verdict for another commit proves
    nothing, which is the same rule ``automerge_guard`` applies through
    ``parse_independent_review_comment`` (#4884/#4885).
    """
    unquoted = _strip_quoted_text(body)
    idx = unquoted.rfind("Independent Exact-Head Acceptance Review")
    if idx >= 0:
        match = _MARKER_VERDICT_AT_SHA.search(unquoted[idx:])
        if match and match.group("verdict").upper() == "PASS" and head_sha_matches(match.group("sha"), commit_sha):
            return True
    return _fleet_approved_review_names_head(unquoted, commit_sha, reviewer_login)


def collect_review_passes_from_github_reviews(
    reviews: Sequence[Mapping[str, Any]],
    pr: int,
    *,
    author_login: str = "",
    contributors: Sequence[Any] | None = None,
) -> tuple[HeadReviewPass, ...]:
    """Build verdict records from GitHub PR reviews (APPROVED, CHANGES_REQUESTED, or COMMENTED FIX-NEEDED).

    Approve independence follows ``contributors`` when supplied, else the legacy
    opener-login rule (#5657).
    """
    _validate_collect_args(pr, author_login)
    rows: list[HeadReviewPass] = []
    for r in reviews:
        if not isinstance(r, Mapping):
            continue
        state = str(r.get("state") or "").upper()
        if state not in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED"}:
            continue
        commit = r.get("commit") or {}
        sha = head_sha_or_empty(commit.get("oid")) if isinstance(commit, Mapping) else ""
        if not sha:
            continue
        reviewer_login = str((r.get("author") or {}).get("login") or "")
        if state == "APPROVED":
            if not _approved_review_is_explicit_pass(str(r.get("body") or ""), sha, reviewer_login):
                continue
            mapped = "approve"
        elif state == "CHANGES_REQUESTED":
            mapped = "reject"
        elif _commented_review_is_fix_needed(str(r.get("body") or ""), sha):
            mapped = "reject"
        else:
            continue
        if mapped == "approve" and not _approve_is_independent(
            reviewer_login,
            reviewer_login,
            author_login,
            contributors,
            reviewer_extra_models=(
                _reviewer_model_from_body(str(r.get("body") or "")),
                *_declared_models_from_body(str(r.get("body") or "")),
            ),
        ):
            continue
        rows.append(
            HeadReviewPass(
                pr=pr,
                head_sha=sha,
                verdict=mapped,
                recorded_at=str(r.get("submittedAt") or ""),
                reviewer_model=reviewer_login,
                reviewer_login=reviewer_login,
                reviewer_provider=_login_provider(reviewer_login),
            )
        )
    return tuple(rows)
