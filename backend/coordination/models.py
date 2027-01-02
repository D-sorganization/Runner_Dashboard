"""Request contracts for the coordination write endpoints (issue #1229).

DbC: every field an RM script receives is validated here first, so a request
that reaches a subprocess is already well-formed and bad input is a 422, never
a 502 from RM. Patterns mirror RM ``shared_scripts/agent_messages.py``
(``_IDENTIFIER`` for sessions, recipients, message ids and goal keys; goal
outcomes <= 250; message text without control characters other than newline
and tab). Free text that RM writes into a lease comment (``intent``,
``reason``) or a ``--goal`` argument must be a single printable line: a line
break there could forge an ``<!-- agent-lease v1 -->`` block (#1244).
Agent roster membership is checked in ``service`` (it may need an RM read).
"""

from __future__ import annotations

import re

from coordination.issue_bounds import MAX_SQLITE_INTEGER
from pydantic import BaseModel, ConfigDict, Field, field_validator

IDENTIFIER = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"  # RM agent_messages._IDENTIFIER
SESSION_PATTERN = rf"^{IDENTIFIER}$"
AGENT_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
# An optional ``owner/`` prefix is accepted (board sessions may carry one) and stripped before RM sees it.
REPO_PATTERN = r"^(?:[A-Za-z0-9-]{1,39}/)?[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"
BRANCH_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._/@+-]{0,199}$"
MESSAGE_ID_PATTERN = rf"^{IDENTIFIER}$"
RECIPIENT_PATTERN = rf"^(\*|{IDENTIFIER})$"
GOAL_KEY_PATTERN = re.compile(IDENTIFIER)
MAX_TEXT = 4000
MAX_GOAL_OUTCOME = 250
MAX_GOALS = 20
TEXT_ALLOWED_CONTROLS = "\n\t"


def single_line(value: str, what: str) -> str:
    """Reject any non-printable character (CR, LF, NEL, U+2028, VT, ...). Pre: ``value`` already stripped."""
    if not value or not value.isprintable():
        raise ValueError(f"{what} must be one non-empty line of printable text")
    return value


def message_text(value: str) -> str:
    """RM ``_text``: non-blank, no control characters except newline and tab."""
    if not value.strip():
        raise ValueError("text must not be blank")
    if any(ord(ch) < 32 and ch not in TEXT_ALLOWED_CONTROLS for ch in value):
        raise ValueError("text must not contain control characters other than newline and tab")
    return value


def bare_repo(value: str) -> str:
    """``owner/name`` → ``name``; rejects ``..`` anywhere. Pre: ``value`` matched ``REPO_PATTERN``."""
    if ".." in value:
        raise ValueError("repo must be a repository name, not a path")
    return value.rsplit("/", 1)[-1]


SCOPE_FORBIDDEN_CHARS = "\\:*?[]"


def normalize_scope_path(raw: str) -> str:
    """Normalise a presence scope to RM's rule (relative, no globs, no ``.``/``..`` parts).

    ``./backend/coordination/`` becomes ``backend/coordination``; anything RM would reject raises
    ``ValueError`` so the caller gets a 422 here instead of a 502 from the board script.
    """
    path = raw.strip()
    while path.startswith("./"):
        path = path[2:]
    path = path.rstrip("/")
    if not path or len(path) > 300 or path.startswith(("-", "/")):
        raise ValueError("paths must be relative, non-empty, at most 300 characters and not start with '-'")
    if any(ch in path for ch in SCOPE_FORBIDDEN_CHARS) or any(p in {"", ".", ".."} for p in path.split("/")):
        raise ValueError(f"path {raw!r} must be a normalised relative path without globs")
    return path


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _SessionRepo(_Body):
    session: str = Field(pattern=SESSION_PATTERN)
    repo: str = Field(pattern=REPO_PATTERN)

    @field_validator("repo")
    @classmethod
    def _repo(cls, value: str) -> str:
        return bare_repo(value)


class PresenceBody(_SessionRepo):
    """``register``: advertise what this session is working on (advisory, not a lock)."""

    agent: str | None = Field(default=None, pattern=AGENT_PATTERN)
    issue: int = Field(gt=0, le=MAX_SQLITE_INTEGER, strict=True)
    branch: str = Field(pattern=BRANCH_PATTERN)
    paths: list[str] = Field(default_factory=list, max_length=50)
    goals: dict[str, str] = Field(default_factory=dict, max_length=MAX_GOALS)
    ttl_hours: float = Field(default=2.0, ge=0.1, le=8.0)

    @field_validator("paths")
    @classmethod
    def _paths(cls, value: list[str]) -> list[str]:
        return [normalize_scope_path(p) for p in value]

    @field_validator("goals")
    @classmethod
    def _goals(cls, value: dict[str, str]) -> dict[str, str]:
        for key, outcome in value.items():
            if not GOAL_KEY_PATTERN.fullmatch(key):
                raise ValueError(f"goal key {key!r} must match {IDENTIFIER}")
            if len(single_line(outcome.strip(), "goal outcome")) > MAX_GOAL_OUTCOME:
                raise ValueError(f"goal outcomes are at most {MAX_GOAL_OUTCOME} characters")
        return {key: outcome.strip() for key, outcome in value.items()}


class ReleaseBody(_SessionRepo):
    """``release``: drop this session's presence."""


class MessageBody(_SessionRepo):
    """``send``: message one session, or ``*`` for everyone working in ``repo``."""

    to: str = Field(pattern=RECIPIENT_PATTERN)
    text: str = Field(min_length=1, max_length=MAX_TEXT)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        return message_text(value)


class AckBody(_SessionRepo):
    """``ack``: confirm receipt (not agreement) of a message."""

    message_id: str = Field(pattern=MESSAGE_ID_PATTERN)


class ClaimBody(_SessionRepo):
    """Lease ``repo#kind#issue`` for ``agent``; 409 when another agent holds it."""

    issue: int = Field(gt=0, le=MAX_SQLITE_INTEGER, strict=True)
    # Lease key space (#5301): an issue claim and a PR claim on one number are independent.
    kind: str = Field(default="issue", pattern="^(issue|pr)$")
    agent: str | None = Field(default=None, pattern=AGENT_PATTERN)
    intent: str = Field(default="implement", min_length=1, max_length=200)
    # Files/dirs the claimant will touch; scopes the aging-PR check to overlapping PRs (#3892).
    paths: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("intent")
    @classmethod
    def _intent(cls, value: str) -> str:
        if value.startswith("-"):
            raise ValueError("intent must not start with '-'")
        return single_line(value, "intent")

    @field_validator("paths")
    @classmethod
    def _paths(cls, value: list[str]) -> list[str]:
        return [normalize_scope_path(p) for p in value]


class ClaimReleaseBody(_SessionRepo):
    """Release this agent's lease on ``repo#kind#issue``."""

    issue: int = Field(gt=0, le=MAX_SQLITE_INTEGER, strict=True)
    kind: str = Field(default="issue", pattern="^(issue|pr)$")
    agent: str | None = Field(default=None, pattern=AGENT_PATTERN)
    # From the claim response; when sent, a stale token is a 409 (#5301).
    lease_token: int | None = Field(default=None, gt=0, strict=True)
    reason: str = Field(default="work completed", min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return single_line(value, "reason")


class JobClaimBody(_SessionRepo):
    """Take a listed job atomically (Fleet Job Board S3, #2784)."""

    issue: int = Field(gt=0, le=MAX_SQLITE_INTEGER, strict=True)
    agent: str | None = Field(default=None, pattern=AGENT_PATTERN)
    intent: str = Field(default="implement", min_length=1, max_length=200)
    ttl_hours: float = Field(default=2.0, ge=0.1, le=8.0)

    @field_validator("intent")
    @classmethod
    def _intent(cls, value: str) -> str:
        if value.startswith("-"):
            raise ValueError("intent must not start with '-'")
        return single_line(value, "intent")


class JobReleaseBody(_SessionRepo):
    """Release a job-board claim; requires the fence returned by claim (#2784)."""

    issue: int = Field(gt=0, le=MAX_SQLITE_INTEGER, strict=True)
    agent: str | None = Field(default=None, pattern=AGENT_PATTERN)
    fence: int = Field(gt=0, strict=True)
    reason: str = Field(default="work completed", min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return single_line(value, "reason")


class JobHeartbeatBody(_SessionRepo):
    """Renew a job-board claim TTL (#2785)."""

    issue: int = Field(gt=0, le=MAX_SQLITE_INTEGER, strict=True)
    fence: int = Field(gt=0, strict=True)
    ttl_hours: float = Field(default=2.0, ge=0.1, le=8.0)


class HubSessionRegisterBody(_Body):
    """Register or heartbeat a hub-local session (Cursor cloud lane, Barb, external agent)."""

    session: str = Field(pattern=SESSION_PATTERN)
    role: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1, max_length=64)
    machine: str = Field(min_length=1, max_length=128)
    repo: str | None = Field(default=None, pattern=REPO_PATTERN)
    target: str | None = Field(default=None, max_length=200)
    ttl_hours: float = Field(default=2.0, ge=0.1, le=24.0)
    epoch: int | None = Field(default=None, ge=1)
    # Lanes-by-model identity (#5675), carried only when the lane explicitly
    # provides it; never inferred from the role/agent name downstream.
    model: str | None = Field(default=None, max_length=128)
    reasoning: str | None = Field(default=None, max_length=128)
    effort: str | None = Field(default=None, max_length=128)
    surface: str | None = Field(default=None, max_length=16)

    @field_validator("repo")
    @classmethod
    def _repo(cls, value: str | None) -> str | None:
        return bare_repo(value) if value else None

    @field_validator("model", "reasoning", "effort")
    @classmethod
    def _lane_text(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return single_line(value.strip(), "lane identity")

    @field_validator("surface")
    @classmethod
    def _surface(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        lowered = value.strip().casefold()
        if lowered not in ("host", "cloud"):
            raise ValueError("surface must be 'host' or 'cloud'")
        return lowered


class TwinSupersedeBody(_Body):
    """Close the open PRs that ``merged_pr`` superseded (#4966). Dry run unless told otherwise."""

    repo: str = Field(pattern=REPO_PATTERN)
    merged_pr: int = Field(gt=0)
    dry_run: bool = True

    @field_validator("repo")
    @classmethod
    def _repo(cls, value: str) -> str:
        return bare_repo(value)
