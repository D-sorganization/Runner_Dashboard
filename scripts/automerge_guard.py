"""Refuse to arm GitHub auto-merge on a pull request a reviewer has held back.

WHY THIS EXISTS
---------------
Fleet automation arms auto-merge using the repository owner's credentials, so
its arm is indistinguishable from a human's. That makes a reviewer's
``gh pr merge <n> --disable-auto`` unenforceable: the next automation pass just
re-arms it. Measured in ``Gasification_Model`` on 2026-08-14, every event
attributed to ``fleet-operator`` (``type=User``, not a bot):

===== ================= ================= ======
PR    disarmed          re-armed          gap
===== ================= ================= ======
#4692 04:15:08Z         04:15:16Z         8s
#4710 04:15:39Z         04:15:45Z         6s
#4711 04:15:50Z         04:15:56Z         6s
#4709 03:38:35Z         04:02:09Z         24m
===== ================= ================= ======

PR #4709 is why this matters: it had auto-merge armed on a diff that DELETED 13
files present on ``main``. The reviewer's only remaining option was to close it.

Every fleet code path that arms auto-merge must go through :func:`arm_auto_merge`
rather than calling ``gh pr merge --auto`` directly. One seam, one policy.

This is the *arming* side of the fix. The enforcing side is the
``Merge-Hold-Guard.yml`` workflow deployed to each repo, which revokes arms this
module failed to prevent (for example, from an agent that shells out on its
own). Neither replaces the other: this one avoids the fight, the guard wins it.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Labels that mean "a human said no". Case-insensitive.
#: ``do-not-automate`` is the pre-existing fleet-wide convention
#: (shared_scripts/agent_identity.DO_NOT_AUTOMATE_LABEL); honouring it here
#: keeps one vocabulary rather than a parallel one.
HOLD_LABELS = frozenset({"do-not-merge", "blocked", "do-not-automate"})

#: Label that acknowledges an intentional deletion of tracked files.
DELETIONS_ACK_LABEL = "deletions-acknowledged"

#: Body opt-out, for repos where the reviewer cannot apply labels.
DELETIONS_ACK_BODY = "deletions-acknowledged:"

#: Substring of the 403 body Claude Code cloud sessions get for any GraphQL call
#: (which ``gh pr merge --auto`` uses). Only this message selects the REST route.
GRAPHQL_BLOCKED_MARKER = "GitHub GraphQL is not available from Claude Code sessions"

#: Injected in tests so the whole module runs hermetically — no gh, no network.
CommandRunner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


#: GOV-1 (#1917): token prefixes. An App installation token (``ghs_``) acts as
#: the agent's bot identity; the others act as the owner's user account. Owner
#: decision 2026-10-10: the owner's personal token is an approved identity, so
#: it is accepted silently. ``--require-app-token`` stays available as opt-in.
APP_TOKEN_PREFIXES = ("ghs_",)
USER_TOKEN_PREFIXES = ("ghp_", "github_pat_", "gho_", "ghu_")

#: Environment variables gh consults, in gh's own precedence order.
TOKEN_ENV_VARS = ("GH_TOKEN", "GITHUB_TOKEN")

#: Exit code when ``--require-app-token`` refuses a non-App token.
EXIT_IDENTITY_REFUSED = 2

#: Exit code when an unverified REST arm could not be revoked (auto-merge may
#: still be ON). Distinct from 1 ("held / not armed") so automation can alert.
EXIT_ARM_MAY_BE_ON = 3

#: Exit code when the armed-PR WIP cap refused ``--arm`` (RD-CI-005, enforce mode).
EXIT_ARM_CAP_REFUSED = 4

#: Hold appeared during merge/enqueue after the API call succeeded (#4315).
EXIT_IN_FLIGHT_HOLD = 5


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` and capture output. Resolved via PATH so Windows finds gh.exe."""
    exe = shutil.which(cmd[0]) or cmd[0]
    return subprocess.run(
        [exe, *cmd[1:]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def classify_token(token: str) -> str:
    """Classify a GitHub token by prefix without ever returning its value.

    Precondition: ``token`` is a ``str`` (empty means no token).
    Postcondition: returns one of ``"app"``, ``"user"``, ``"unknown"``, ``"none"``.
    """
    if not isinstance(token, str):
        raise TypeError("token must be a str")
    value = token.strip()
    if not value:
        return "none"
    if value.startswith(APP_TOKEN_PREFIXES):
        return "app"
    if value.startswith(USER_TOKEN_PREFIXES):
        return "user"
    return "unknown"


def active_token_kind(env: Mapping[str, str] | None = None, *, runner: CommandRunner = _default_runner) -> str:
    """Return the kind of token gh will use: env vars first, then ``gh auth token``.

    The token value stays local to this function; only its kind is returned.
    """
    source = os.environ if env is None else env
    for var in TOKEN_ENV_VARS:
        if source.get(var, "").strip():
            return classify_token(source[var])
    try:
        proc = runner(["gh", "auth", "token"])
    except OSError:
        return "none"
    if proc.returncode != 0:
        return "none"
    return classify_token(proc.stdout or "")


_IDENTITY_WARNINGS = {
    "unknown": (
        "GOV-1: the active GitHub token type is unrecognised; cannot confirm it "
        "is a GitHub App installation token (ghs_) (#1917)."
    ),
    "none": (
        "GOV-1: no GitHub token found (GH_TOKEN, GITHUB_TOKEN or gh auth); "
        "cannot confirm a GitHub App identity (#1917)."
    ),
}


def check_token_identity(
    *,
    require_app_token: bool,
    env: Mapping[str, str] | None = None,
    runner: CommandRunner = _default_runner,
) -> bool:
    """Check the active token; personal tokens are owner-approved (GOV-1).

    App and personal/user tokens pass silently unless ``require_app_token`` is
    set, in which case only an App token passes. An unrecognised or missing
    token logs an advisory warning. Returns ``False`` only when
    ``require_app_token`` is set and the token is not an App token.
    The token itself is never logged.
    """
    kind = active_token_kind(env, runner=runner)
    if kind == "app":
        return True
    if kind == "user":
        if require_app_token:
            logger.warning(
                "WARNING: GOV-1: --require-app-token set but the active token is "
                "a personal/user token, not a GitHub App token (ghs_) (#1917)."
            )
            return False
        logger.debug("GOV-1: personal/user token in use (owner-approved).")
        return True
    logger.warning("WARNING: %s", _IDENTITY_WARNINGS[kind])
    return not require_app_token


@dataclass(frozen=True)
class HoldVerdict:
    """Why a pull request may not have auto-merge armed."""

    held: bool
    reasons: tuple[str, ...] = ()
    #: Populated on evaluation failure. A verdict that could not be computed is
    #: treated as HELD, so a broken token or a rate limit never opens the gate.
    error: str | None = None
    #: Head SHA the verdict was computed against; the arm is pinned to it.
    head_sha: str = ""
    #: Base branch and GraphQL node id of the PR, for queue-aware fallbacks.
    base_ref: str = ""
    node_id: str = ""
    #: Head branch name, and whether it lives in the base repo (a fork's branch
    #: must never be deleted via the base repo's refs).
    head_ref: str = ""
    head_in_base_repo: bool = False
    #: ``head_sha`` when an independent PASS is recorded at exactly that head,
    #: else empty. "No objection" is not a PASS (#4249 B-02).
    pass_head_sha: str = ""
    #: GitHub html_url of the independent approval comment, when a PASS is recorded.
    approval_link: str = ""
    #: UTC stamp of the verdict row behind ``pass_head_sha``, empty without a PASS.
    #: The #4678 re-queue gate reads it as the #4831 supersession stamp: an
    #: independent exact-head PASS recorded *after* a manual dequeue makes that
    #: hold stale, so the guard arms the head the reviewer has since approved.
    pass_created_at: str = ""
    #: Login of the App that recorded the PASS behind ``pass_head_sha``, empty
    #: without one. The #4831 supersession only answers a named manual dequeue
    #: when this login is the dequeuer's own (#4972); another reviewer's PASS
    #: leaves the reviewer's veto standing.
    pass_author_login: str = ""
    #: Logins of *every* eligible independent PASS at ``pass_head_sha``, newest
    #: first (#5644 item 4). The latest PASS login alone would let a later PASS
    #: from another App displace the dequeuer's own earlier reapproval; the
    #: re-queue gate answers each named dequeue with its own login.
    pass_author_logins: tuple[str, ...] = ()
    #: (login, created_at) of every eligible independent PASS at ``pass_head_sha``
    #: (#5653 review). A PASS filed before a manual dequeue does not answer it,
    #: so the re-queue gate checks each named dequeuer's own stamps too.
    pass_at_by_login: tuple[tuple[str, str], ...] = ()
    #: Latest independent PASS pinned to a previous head the PR actually had,
    #: set only when no PASS covers the current head (#5126). A synchronize
    #: pushed past that approval, so an arm granted on it is stale.
    stale_pass_head_sha: str = ""

    def describe(self) -> str:
        if not self.held:
            return "no hold in effect"
        if self.reasons:
            text = "; ".join(self.reasons)
            return f"{text}; {self.error}" if self.error else text
        return self.error or "unknown hold"


@dataclass(frozen=True)
class ArmResult:
    """Outcome of an :func:`arm_auto_merge` call."""

    armed: bool
    verdict: HoldVerdict
    detail: str = ""
    #: True only when an unverified REST arm could not be revoked: GitHub may
    #: still auto-merge the PR. Callers must surface this loudly.
    auto_merge_may_be_on: bool = False
    #: Kept for callers' compatibility; arm-only policy (#4249) never merges,
    #: so :func:`arm_auto_merge` always leaves this False.
    merged: bool = False
    #: True when a hold appeared after merge/enqueue completed; still a failure (#4315).
    in_flight_hold_after_completion: bool = False
    #: True when the PR was armed or merged with no independent PASS at its head
    #: (allowed only while the PASS requirement is off; #4249 B-02).
    pass_missing: bool = False

    def reason(self) -> str:
        """Why the PR is not armed: ``detail`` when set, else the hold verdict."""
        return self.detail or self.verdict.describe()


@dataclass
class _PullRequest:
    number: int
    draft: bool
    labels: list[str] = field(default_factory=list)
    body: str = ""
    head_sha: str = ""
    #: Issue-comment count GitHub declares for the PR, or ``None`` when the
    #: payload did not say. Fewer comments than this means a truncated read (#4746).
    comment_count: int | None = None
    #: The PR author's GitHub login, or ``""`` when the payload did not say. Only consulted
    #: when no author *model* resolves: a fleet App login other than the author's own is
    #: then the unforgeable independence axis (#4954, the AD#5995 collate dequeue).
    author_login: str = ""


class IncompleteCommentHistory(RuntimeError):
    """A verdict surface could not be read in full, so the PR's review history is unknown.

    Covers both reads that carry verdicts (#4802): the issue comments and the pull-request
    Reviews. A ``gh api --paginate`` read can come back with exit code 0 and a short body
    (the EOF and resource-limit failures recorded on UpstreamDrift in #4746), which
    would silently hide both an independent verdict and the guard's own disarm
    marker. Treated as unreadable, never as absent.
    """


def _gh_json(runner: CommandRunner, args: Sequence[str]) -> object:
    proc = runner(["gh", *args])
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    text = proc.stdout.strip()
    return json.loads(text) if text else None


def _gh_lines(runner: CommandRunner, args: Sequence[str]) -> list[str]:
    proc = runner(["gh", *args])
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _head_arrival(runner: CommandRunner, repo: str, pr: int, sha: str) -> str:
    """Return the GitHub-side time ``sha`` became the head of ``repo#pr``, or ``""``.

    Pre: ``sha`` is the head commit SHA of pull request ``pr`` in ``repo``.
    Post: an ISO-8601 UTC timestamp assigned by GitHub, or the empty string
    when none can be established.

    Why not the commit's ``committer.date``: the contributor writes it, so a
    future-dated commit would postdate any reviewer disarm and let automation
    re-arm at once. The earliest ``created_at`` among the check suites for the
    SHA is set by GitHub when the push lands and cannot be forged. (The PR
    timeline's ``committed`` events carry the same author-controlled date, and
    ``head_ref_force_pushed`` covers only force-pushes.) A later suite for the
    same SHA never moves the minimum.

    The suite time is when the SHA *first* got checks, which predates the PR if
    a branch is reset or force-pushed to a SHA seen elsewhere. So the result is
    ``max(earliest suite, latest head_ref_force_pushed event)``. If the timeline
    call fails the suite time alone is used: that can only over-hold, never
    re-arm early.
    """
    if not sha:
        return ""
    lines = _gh_lines(
        runner,
        [
            "api",
            f"repos/{repo}/commits/{sha}/check-suites?per_page=100",
            "--paginate",
            "--jq",
            ".check_suites[].created_at",
        ],
    )
    if not lines:
        return ""
    arrived = min(lines)
    try:
        pushes = _gh_lines(
            runner,
            [
                "api",
                f"repos/{repo}/issues/{pr}/timeline?per_page=100",
                "--paginate",
                "--jq",
                '.[] | select(.event == "head_ref_force_pushed") | .created_at',
            ],
        )
    except RuntimeError:
        return arrived
    return max([arrived, *pushes])


def _obj(value: object) -> dict[str, Any]:
    """``value`` if it is a JSON object, else ``{}``: a malformed payload field
    reads as absent rather than raising past the fail-closed handler."""
    return value if isinstance(value, dict) else {}


def _pull_from(raw: dict[str, Any], pr: int) -> _PullRequest:
    """Project the REST pull-request payload onto the fields the hold reads."""
    labels = raw.get("labels") or []
    declared = raw.get("comments")
    return _PullRequest(
        number=pr,
        draft=bool(raw.get("draft")),
        labels=[str(_obj(item).get("name", "")) for item in labels],
        body=str(raw.get("body") or ""),
        head_sha=str(_obj(raw.get("head")).get("sha") or ""),
        comment_count=int(declared) if isinstance(declared, int) and not isinstance(declared, bool) else None,
        author_login=str(_obj(raw.get("user")).get("login") or ""),
    )


# GitHub emits ``auto_merge_disabled`` itself when a PR is closed, stamped with
# the closing account. The REST timeline carries no ``reason`` on that event
# (Gasification_Model#5344), so a disarm within this many seconds of a ``closed``
# event is the close's side effect, not a reviewer decision.
_CLOSE_DISARM_WINDOW_SECONDS = 5

_DISARM_TIMELINE_JQ = (
    '.[] | select(.event == "auto_merge_disabled" or .event == "closed") '
    '| "\\(.created_at)\\t\\(.event)\\t\\(.actor.login // "")"'
)

#: Accounts whose disarms are the Merge-Hold-Guard workflow enforcing a hold that
#: is already visible, never a reviewer's decision.
WORKFLOW_GUARD_ACTORS = frozenset({"github-actions[bot]"})

#: Hidden marker on the comment this module posts when it disarms a PR itself.
GUARD_DISARM_MARKER = "<!-- automerge-guard:disarm -->"

#: Hidden marker on the comment this module posts when it takes a PR out of the
#: merge queue, carrying the reason that made it do so (#4784).
GUARD_DEQUEUE_MARKER = "<!-- automerge-guard:dequeue -->"

#: Start of every ``ArmResult.detail`` the #4678 suppression gate refuses with.
#: The re-queue scanner classifies on it so a suppression never reads as failure.
REQUEUE_SUPPRESSED_PREFIX = "re-queue suppressed"

#: A disarm is the guard's own when the same account posted the marker this close to it.
_GUARD_DISARM_WINDOW_SECONDS = 120


@dataclass(frozen=True)
class _Disarm:
    stamp: str
    actor: str = ""


def _seconds(stamp: str) -> float:
    """Epoch seconds of an ISO-8601 UTC timestamp such as ``2026-10-14T12:57:15Z``."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _disarm_events(run: CommandRunner, repo: str, pr: int) -> tuple[list[_Disarm], list[str]]:
    """Every ``auto_merge_disabled`` (with its actor) and every ``closed`` stamp.

    Post: disarms by any account are returned, bots included (#4249 B-04): in this
    fleet reviewers are bots, so dropping bot disarms let a held PR be re-armed.
    A later re-arm is deliberately NOT read: agents re-arm within seconds of any
    disarm, so it cannot cancel a hold. Raises ``RuntimeError`` if the timeline is
    unreadable.
    """
    disarms: list[_Disarm] = []
    closes: list[str] = []
    lines = _gh_lines(
        run,
        [
            "api",
            f"repos/{repo}/issues/{pr}/timeline?per_page=100",
            "--paginate",
            "--jq",
            _DISARM_TIMELINE_JQ,
        ],
    )
    for line in lines:
        stamp, event, actor = (line.split("\t") + ["", ""])[:3]
        if event == "auto_merge_disabled":
            disarms.append(_Disarm(stamp, actor.strip()))
        elif event == "closed":
            closes.append(stamp)
    return disarms, closes


def _is_close_side_effect(disarm: str, closes: Sequence[str]) -> bool:
    """True when ``disarm`` is GitHub's automatic disarm of a PR close."""
    return any(0 <= _seconds(disarm) - _seconds(close) <= _CLOSE_DISARM_WINDOW_SECONDS for close in closes)


def _guard_disarm_marks(run: CommandRunner, repo: str, pr: int, expected: int | None = None) -> list[_Disarm]:
    """``(created_at, login)`` of every guard-disarm marker comment on the PR."""
    marks: list[_Disarm] = []
    for comment in _issue_comments(run, repo, pr, expected):
        if GUARD_DISARM_MARKER in str(comment.get("body") or ""):
            login = str(_obj(comment.get("user")).get("login") or "")
            marks.append(_Disarm(str(comment.get("created_at") or ""), login))
    return marks


def _is_guard_own(disarm: _Disarm, marks: Sequence[_Disarm]) -> bool:
    """True when the disarming account marked this disarm as the guard's own."""
    if not disarm.actor:
        return False
    for mark in marks:
        if mark.actor != disarm.actor or not mark.stamp:
            continue
        if abs(_seconds(mark.stamp) - _seconds(disarm.stamp)) <= _GUARD_DISARM_WINDOW_SECONDS:
            return True
    return False


def _reviewer_disarms(
    run: CommandRunner, repo: str, pr: int, arrived: str, disarms: Sequence[_Disarm], expected: int | None = None
) -> list[_Disarm]:
    """Disarms since the head arrived that the guard did not make itself.

    Comments are read only when a disarm is left to explain. Unreadable or incomplete
    comments excuse nothing (fail closed).
    """
    pending = [d for d in disarms if not arrived or d.stamp > arrived]
    if not pending:
        return []
    try:
        marks = _guard_disarm_marks(run, repo, pr, expected)
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return pending
    return [d for d in pending if not _is_guard_own(d, marks)]


def _disarm_reasons(run: CommandRunner, repo: str, pr: int, sha: str, comment_count: int | None = None) -> list[str]:
    """Signal 3: an account disarmed auto-merge since the head arrived.

    Any account counts, bot or human (#4249 B-04). Not counted: the side effect
    of closing the PR, the Merge-Hold-Guard workflow, and a disarm this module
    made and marked itself. A later re-arm does not supersede a disarm (a new
    push does, via the head arrival time). Raises ``RuntimeError`` if unreadable.
    """
    all_disarms, closes = _disarm_events(run, repo, pr)
    disarms = [
        d for d in all_disarms if d.actor not in WORKFLOW_GUARD_ACTORS and not _is_close_side_effect(d.stamp, closes)
    ]
    if not disarms:
        return []
    arrived = _head_arrival(run, repo, pr, sha)
    held = _reviewer_disarms(run, repo, pr, arrived, disarms, comment_count)
    if not held:
        return []
    last = max(held, key=lambda d: d.stamp)
    who = last.actor or "a reviewer"
    if not arrived:
        return [
            f"{who} disabled auto-merge at {last.stamp} and the server-side arrival time of the head commit is unknown"
        ]
    return [
        f"{who} disabled auto-merge at {last.stamp}, after the "
        f"head commit arrived ({arrived}) — no push has superseded it"
    ]


def _repo_root_on_path() -> None:
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))


def _issue_comments(run: CommandRunner, repo: str, pr: int, expected: int | None = None) -> list[dict[str, Any]]:
    """Every issue comment on ``repo#pr``, proven complete when ``expected`` is known.

    Post: returns a list of at least ``expected`` rows. Raises
    :class:`IncompleteCommentHistory` when the paginated read delivered fewer, so a
    short page can never read as "that verdict was never posted" (#4746).
    """
    payload = _gh_json(run, ["api", f"repos/{repo}/issues/{pr}/comments?per_page=100", "--paginate"])
    if not isinstance(payload, list):
        raise RuntimeError(f"unreadable issue comments for {repo}#{pr}")
    rows = [item for item in payload if isinstance(item, dict)]
    if expected is not None and len(rows) < expected:
        raise IncompleteCommentHistory(f"incomplete_comment_history:{len(rows)}_of_{expected}_on_{repo}#{pr}")
    return rows


#: Pages of ``/pulls/{pr}/reviews`` the guard will read before giving up (#4802). A PR with
#: more filed reviews than this is rare enough that refusing to judge it beats guessing.
MAX_REVIEW_PAGES = 5


def _pr_reviews(run: CommandRunner, repo: str, pr: int) -> list[dict[str, Any]]:
    """Every review submission on ``repo#pr``, with completeness proven page by page.

    Pre: ``pr`` is a pull request in ``repo``. Post: rows in the REST
    ``/pulls/{pr}/reviews`` shape, or :class:`IncompleteCommentHistory` when no page
    came back short of ``per_page`` inside ``MAX_REVIEW_PAGES``, and
    ``RuntimeError`` when any page is unreadable.

    Why this surface at all: a verdict publisher files its decision as a review, and
    only repeats it in a comment. Comments alone therefore hide both halves of the
    record — an approval that should clear the gate and a formal
    ``CHANGES_REQUESTED`` objection that should hold it (#4782, #4802).

    Why the query travels as ``-F`` tokens under an explicit ``-X GET``: on Windows
    hosts the fleet-gh wrapper is a batch script, and cmd.exe splits an inline
    ``...&page=N`` URL at the ``&``, so the guard reads a truncated URL (#4827).
    ``-X GET`` is load-bearing — fields without it make gh api POST, which on this
    route would file a review instead of reading them.
    """
    rows: list[dict[str, Any]] = []
    for page in range(1, MAX_REVIEW_PAGES + 1):
        payload = _gh_json(
            run,
            [
                "api",
                "-X",
                "GET",
                f"repos/{repo}/pulls/{pr}/reviews",
                "-F",
                "per_page=100",
                "-F",
                f"page={page}",
            ],
        )
        if not isinstance(payload, list):
            raise RuntimeError(f"unreadable reviews for {repo}#{pr}")
        rows += [item for item in payload if isinstance(item, dict)]
        if len(payload) < 100:
            return rows
    raise IncompleteCommentHistory(f"incomplete_review_history:{len(rows)}_on_{repo}#{pr}")


def _commit_messages(commits: Sequence[dict[str, Any]]) -> list[str]:
    """The messages of ``repo#pr``'s commit rows, whose trailers name the author lane."""
    messages: list[str] = []
    for item in commits:
        commit = item.get("commit")
        if isinstance(commit, dict):
            messages.append(str(commit.get("message") or ""))
    return messages


def _commit_rows(run: CommandRunner, repo: str, pr: int) -> list[dict[str, Any]]:
    """``repo#pr``'s commit rows, which carry each commit's SHA, committer date, tree and parents.

    Raises ``RuntimeError`` on an empty list, a non-mapping row, or a half-formed
    row (no SHA string, a non-mapping ``commit``, a non-string message, or a
    non-mapping ``author``): silently dropping such rows let an unreadable
    contributor set read as independent (#5337 review).
    """
    payload = _gh_json(run, ["api", f"repos/{repo}/pulls/{pr}/commits?per_page=100", "--paginate"])
    if not isinstance(payload, list) or not payload:
        raise RuntimeError(f"unreadable commits for {repo}#{pr}")
    rows: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            raise RuntimeError(f"unreadable commits for {repo}#{pr}")
        sha = item.get("sha")
        commit = item.get("commit")
        author = item.get("author")
        login = author.get("login") if isinstance(author, dict) else None
        if (
            not isinstance(sha, str)
            or not sha.strip()
            or not isinstance(commit, dict)
            or not isinstance(commit.get("message"), str)
            or (author is not None and not isinstance(author, dict))
            or (login is not None and not isinstance(login, str))
        ):
            raise RuntimeError(f"unreadable commits for {repo}#{pr}")
        rows.append(item)
    return rows


def _commit_shas(run: CommandRunner, repo: str, pr: int) -> list[str]:
    """The SHAs recorded on ``repo#pr``'s commits: heads this PR has actually had.

    Used to tell a stale-but-real verdict (pinned to a superseded head, retired by
    the push) from one pinned to a SHA the PR never had — a typo or a fabrication,
    which no push can retire. Failing to read it must not change any verdict the
    current head accepts, so an empty result disables that extra check.
    """
    return [str(item["sha"]) for item in _commit_rows(run, repo, pr) if item.get("sha")]


def _reviews_and_author_families(
    pull: _PullRequest,
    author_model: str,
    commits: Sequence[dict[str, Any]],
    comments: Sequence[dict[str, Any]],
    review_rows: Sequence[dict[str, Any]],
) -> tuple[list[Any], frozenset[str], str]:
    """``(verdict rows, model families that wrote the pull, refusal)`` (RM #3431/#3436, #5615).

    Pre: every row list was read completely. Post: ``refusal`` is a hold reason when a
    commit's ``Model:`` trailer names no known family. A shared general-App PASS is a row
    only when ``shared_login_pass`` accepts it against all of these rows.
    """
    from shared_scripts.independent_exact_head_review import (  # noqa: PLC0415
        SharedLoginEvidence,
        author_label_models,
        parse_github_reviews,
        parse_issue_comments,
    )
    from shared_scripts.model_families import author_families_or_refusal  # noqa: PLC0415

    author = pull.author_login
    families, refusal = author_families_or_refusal(commits, author, author_model, *author_label_models(pull.labels))
    evidence = SharedLoginEvidence(pull.head_sha, commits, (*comments, *review_rows), families)
    reviews = [
        *parse_issue_comments(comments, pr_number=pull.number, author_login=author, evidence=evidence),
        *parse_github_reviews(review_rows, author_login=author, evidence=evidence),
    ]
    return reviews, families, refusal


def _independent_review_state(
    run: CommandRunner, repo: str, pr: int, pull: _PullRequest
) -> tuple[list[str], str, str, str, str, str, tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Signal 5 (#4315, #4323) plus the PASS evidence (#4249 B-02).

    Both verdict surfaces are read, the same set the review-arm hub binds on
    (``backend/staff/review_arm/armer.py::_standing_veto``, #4782): issue comments and
    the pull-request Reviews. A reviewer's decision lives on the Reviews surface and is
    only repeated in a comment, so comments alone dequeued approved heads and armed
    rejected ones (#4802).

    Returns ``(hold_reasons, pass_head_sha, approval_link, pass_created_at,
    pass_author_login, stale_pass_head_sha, pass_author_logins,
    pass_at_by_login)``. ``pass_head_sha`` is the PR head when the latest
    independent verdict at that head is PASS, else empty; ``stale_pass_head_sha``
    is the latest independent PASS pinned to a previous head in the PR history
    while the current head has none (#5126). ``approval_link`` is the
    GitHub html_url of the approval comment; ``pass_created_at`` is that PASS row's
    UTC stamp — the evidence the #4831 stale-dequeue supersession is measured
    against (#4831) — and ``pass_author_login`` names who filed it, which #4972
    requires before that supersession may answer a named manual dequeue.
    """
    _repo_root_on_path()
    from shared_scripts.independent_exact_head_review import (  # noqa: PLC0415
        contributors_from_commits,
        independent_review_hold_reason,
        latest_independent_verdict_record_at_head,
        resolve_author_model,
    )

    try:
        comments = _issue_comments(run, repo, pr, pull.comment_count)
        review_rows = _pr_reviews(run, repo, pr)
        commits = _commit_rows(run, repo, pr)
        messages = _commit_messages(commits)
        # A reviewer that wrote any commit on the branch is not independent (#5336);
        # an unidentifiable/malformed history or one naming no head fails closed here.
        contributors = contributors_from_commits(commits, head_sha=pull.head_sha)
    except IncompleteCommentHistory as exc:
        return [f"independent verdict history is incomplete and cannot be trusted ({exc})"], "", "", "", "", "", (), ()
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return ["independent exact-head review state is unreadable"], "", "", "", "", "", (), ()
    try:
        commit_shas = _commit_shas(run, repo, pr)
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        # Head history unknown: the stale-vs-typo distinction cannot be made, so the
        # verdict reads keep their pre-existing (prefix-only) semantics.
        commit_shas = []
    known_shas = [pull.head_sha, *commit_shas] if commit_shas else []
    author_model = resolve_author_model(
        labels=pull.labels,
        commit_messages=messages,
        author_login=pull.author_login,
    )
    reviews, families, refusal = _reviews_and_author_families(pull, author_model, commits, comments, review_rows)
    selection: dict[str, Any] = {
        "head_sha": pull.head_sha,
        "author_model": author_model,
        "author_login": pull.author_login,
        "contributors": contributors,
        "author_families": families,
    }
    reasons = [refusal] if refusal else []
    reasons += independent_review_hold_reason(reviews, labels=pull.labels, known_shas=known_shas, **selection)
    reasons += _conflicting_verdict_reasons(reviews, pull.head_sha)
    winner, approval_link = latest_independent_verdict_record_at_head(reviews, **selection)
    accepted = winner is not None and winner.verdict == "PASS" and not reasons
    stale_pass, pass_logins, pass_at_by_login = _pass_evidence(
        reviews,
        accepted=accepted,
        head_sha=pull.head_sha,
        author_model=author_model,
        author_login=pull.author_login,
        known_shas=known_shas,
        contributors=contributors,
        author_families=families,
    )
    return (
        reasons,
        pull.head_sha if accepted else "",
        approval_link if accepted else "",
        winner.created_at if accepted and winner is not None else "",
        winner.reviewer_login if accepted and winner is not None else "",
        stale_pass,
        pass_logins,
        pass_at_by_login,
    )


def _pass_evidence(
    reviews: Sequence[Any],
    *,
    accepted: bool,
    head_sha: str,
    author_model: str,
    author_login: str,
    known_shas: Sequence[str],
    contributors: Sequence[Any] = (),
    author_families: frozenset[str] = frozenset(),
) -> tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]]:
    """(stale PASS head, eligible PASS logins, eligible PASS stamps) for the certified verdict state."""
    if accepted:
        from shared_scripts.independent_exact_head_review import (  # noqa: PLC0415
            independent_passes_at_head,
            is_shared_reviewer_login,
        )

        eligible = independent_passes_at_head(
            reviews,
            head_sha=head_sha,
            author_model=author_model,
            author_login=author_login,
            contributors=contributors,
            author_families=author_families,
        )
        # Only a login that proves its reviewer may answer a manual dequeue (#5615).
        passes = tuple(row for row in eligible if not is_shared_reviewer_login(row[0]))
        logins = tuple(dict.fromkeys(login for login, _stamp in passes))
        return "", logins, passes
    stale = _stale_pass_head_sha(
        reviews,
        head_sha=head_sha,
        author_model=author_model,
        author_login=author_login,
        known_shas=known_shas,
        contributors=contributors,
    )
    return stale, (), ()


def _stale_pass_head_sha(
    reviews: Sequence[Any],
    *,
    head_sha: str,
    author_model: str,
    author_login: str,
    known_shas: Sequence[str],
    contributors: Sequence[Any] = (),
) -> str:
    """Latest independent PASS pinned to a previous head, or ``""`` (#5126).

    A PASS pinned to a SHA the PR never had cannot prove a synchronize moved
    the head, so history must name the recorded SHA (``known_shas``) before
    this reports stale; without history the answer stays empty.
    """
    if not head_sha or not known_shas:
        return ""
    _repo_root_on_path()
    from shared_scripts.independent_exact_head_review import (  # noqa: PLC0415
        ACCEPT_VERDICT,
        head_sha_matches,
        non_author_pass_for_unknown_author,
        normalize_model_token,
        reviewer_is_same_provider_lane,
        verdict_is_independent,
    )

    current = normalize_model_token(head_sha)
    previous = [s for s in known_shas if normalize_model_token(s) not in {"", current}]
    if not previous:
        return ""
    candidates = []
    for row in reviews:
        if row.verdict != ACCEPT_VERDICT or not row.head_sha:
            continue
        if head_sha_matches(row.head_sha, head_sha, known_shas=known_shas):
            continue
        if not any(head_sha_matches(row.head_sha, prior, known_shas=known_shas) for prior in previous):
            continue
        if author_model:
            eligible = verdict_is_independent(
                row, author_model, contributors=contributors
            ) and not reviewer_is_same_provider_lane(row.reviewer_login, author_model)
        else:
            eligible = non_author_pass_for_unknown_author(row, author_login, contributors=contributors)
        if eligible:
            candidates.append(row)
    if not candidates:
        return ""
    return str(max(candidates, key=lambda row: row.created_at or "").head_sha)


def _conflicting_verdict_reasons(reviews: Sequence[Any], head_sha: str) -> list[str]:
    """Hold a head whose independent reviewers disagreed, even if the later PASS won.

    Signal 5 reads the *latest* verdict at the head, so a PASS posted after a
    FIX-NEEDED at the same commit clears the hold — while nothing was pushed to
    answer the objection. Conflicting verdicts at one head are an unresolved
    review, not a passed one, and re-arming over them is what let a held PR back
    onto the merge queue (#4746, replay of UD#15983/#15986).

    Only reviewer objections conflict. A ``REVIEW-ABORTED`` barrier is an infrastructure
    fact that Signal 5 already holds, and a strictly later independent PASS retires it;
    counting it here would re-hold a head the re-review cleared (#4992).
    """
    _repo_root_on_path()
    from shared_scripts.independent_exact_head_review import (  # noqa: PLC0415
        ACCEPT_VERDICT,
        VETO_VERDICTS,
        head_sha_matches,
        normalize_model_token,
        withdrawn_reviewer_models,
    )

    if not head_sha:
        return []
    at_head = [row for row in reviews if head_sha_matches(row.head_sha, head_sha)]
    withdrawn = withdrawn_reviewer_models(reviews, head_sha=head_sha)
    blocked = [
        row
        for row in at_head
        if row.verdict in VETO_VERDICTS and normalize_model_token(row.reviewer_model) not in withdrawn
    ]
    passed = [row for row in at_head if row.verdict == ACCEPT_VERDICT]
    if not blocked or not passed:
        return []
    first = min(blocked, key=lambda row: row.created_at or "")
    return [
        f"conflicting independent exact-head verdicts at {head_sha}: "
        f"{first.verdict} at {first.created_at} was never superseded by a push, "
        f"so the later PASS does not retire it"
    ]


#: Arming a clean PR goes through ``enqueuePullRequest``, so disarming has to go
#: through ``dequeuePullRequest`` too. Both queries name a single pull request and
#: carry no connection: the bulk reads in this module stay on REST
#: (``_gh_lines``/``_gh_json`` with ``--paginate``) because the oversized GraphQL
#: snapshots are what died of ``unexpected EOF`` on UpstreamDrift (#4746).
DEQUEUE_STATE_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) {"
    " pullRequest(number: $number) { id mergeQueueEntry { position } } } }"
)

DEQUEUE_MUTATION = "mutation($id: ID!) { dequeuePullRequest(input: {id: $id}) { mergeQueueEntry { id } } }"


def _merge_queue_probe(run: CommandRunner, repo: str, pr: int) -> tuple[bool | None, str, str]:
    """Read ``mergeQueueEntry`` for one PR. Returns ``(queued, node_id, error)``.

    Post: ``queued`` is True/False when GitHub answered, ``None`` when the state
    could not be read. ``None`` is never coerced to False — an unreadable queue is
    assumed to still hold the PR, the same polarity as ``_base_has_merge_queue``.
    """
    owner, _, name = repo.partition("/")
    if not owner or not name:
        return None, "", f"repository {repo!r} is not owner/name"
    try:
        payload = _gh_json(
            run,
            [
                "api",
                "graphql",
                "-f",
                f"query={DEQUEUE_STATE_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={pr}",
            ],
        )
    except (RuntimeError, json.JSONDecodeError, OSError, ValueError) as exc:
        return None, "", str(exc)
    pull = _obj(_obj(_obj(_obj(payload).get("data")).get("repository")).get("pullRequest"))
    if "mergeQueueEntry" not in pull:
        return None, "", f"merge-queue state missing from the response for {repo}#{pr}"
    return pull.get("mergeQueueEntry") is not None, str(pull.get("id") or ""), ""


def _try_dequeue_routes(repo: str, pr: int, run: CommandRunner, *, node_id: str, reason: str = "") -> tuple[bool, str]:
    """Take ``repo#pr`` out of the merge queue; return ``(attempted, error)``.

    Precondition: ``reason`` names why the caller is removing the PR. An empty
    reason refuses the dequeue before any call to GitHub: the 2026-11-15..29
    effectiveness audit found 92 of 122 merge-queue removals with no logged
    reason, and a silent ``dequeuePullRequest`` is exactly what must not leave
    this guard (#4784).

    The GraphQL mutation is primary because it is the exact counterpart of the
    enqueue that put the PR there; the REST route is the fallback for runners
    whose GraphQL writes are blocked (#4251). Neither is proof on its own — the
    caller re-reads ``mergeQueueEntry``.

    Post: ``error`` keeps the primary GraphQL failure. On Tools#6192 the REST
    fallback answered ``404 Not Found`` and overwrote the real
    ``dequeuePullRequest`` message, so the pass logged a diagnosis GitHub never
    gave and the actual refusal was lost (#4788).
    """
    if not reason.strip():
        return False, f"dequeue of {repo}#{pr} refused: a logged reason is required (#4784)"
    mutation_error = ""
    if node_id:
        proc = run(["gh", "api", "graphql", "-f", f"query={DEQUEUE_MUTATION}", "-f", f"id={node_id}"])
        if proc.returncode == 0:
            return True, ""
        mutation_error = proc.stderr.strip() or proc.stdout.strip()
    rest = run(["gh", "api", "-X", "DELETE", f"repos/{repo}/pulls/{pr}/merge-queue"])
    if rest.returncode == 0:
        return True, ""
    rest_error = rest.stderr.strip() or rest.stdout.strip()
    return False, "; ".join(part for part in (mutation_error, rest_error) if part)


def _auto_merge_present(run: CommandRunner, repo: str, pr: int) -> bool | None:
    """Read whether ``repo#pr`` still carries an auto-merge request.

    Post: ``True`` armed, ``False`` cleared, ``None`` unreadable. Only GitHub's own
    ``true``/``false`` answers settle the question; an error, an empty answer or a
    body that is not that boolean returns ``None`` so the caller fails closed. An
    absent arm is never inferred from a read that did not answer (#4788).
    """
    proc = run(["gh", "api", f"repos/{repo}/pulls/{pr}", "--jq", ".auto_merge != null"])
    if proc.returncode != 0:
        return None
    answer = proc.stdout.strip().lower()
    if answer in {"true", "false"}:
        return answer == "true"
    return None


def _mark_guard_dequeue(repo: str, pr: int, reason: str, run: CommandRunner) -> None:
    """Log a verified queue removal on the PR with the reason that caused it (#4784).

    Wording guard: none of the suppression phrases in
    ``backend/coordination/merge_shepherd.py`` may appear, or the guard's own
    audit note would block the next legitimate arm. A failed post is logged,
    not raised: the dequeue already happened and must not be masked.
    """
    body = (
        f"{GUARD_DEQUEUE_MARKER}\n"
        "The merge guard removed this pull request from the merge queue.\n\n"
        f"Reason: {reason}\n\n"
        "This note is a queue-hygiene audit entry (RD#4784), not a hold and not a verdict; "
        "re-queueing is possible once the reason above is resolved."
    )
    proc = run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments", "-f", f"body={body}"])
    if proc.returncode != 0:
        logger.warning("Could not log the dequeue reason on %s#%s: %s", repo, pr, proc.stderr.strip())


def _try_disarm_routes(
    repo: str, pr: int, run: CommandRunner, *, queue_expected: bool = False, reason: str = ""
) -> tuple[bool, str]:
    """Try every disarm route GitHub serves; return ``(disarmed, error)``.

    Precondition: ``queue_expected`` is True when the caller's own read says the
    PR has a live merge-queue entry, and ``reason`` then carries the dequeue's
    required audit reason into :func:`_try_dequeue_routes` (#4784).
    Postcondition: with ``queue_expected`` set, ``disarmed`` is True only after a
    re-read proves ``mergeQueueEntry`` is null and the arm is cleared by an
    ``auto_merge`` read-back when no disarm route reported success; that verified
    removal is logged on the PR via :func:`_mark_guard_dequeue` (#4746, #4788).

    ``gh pr merge --disable-auto`` is the supported auto-merge route
    (``disablePullRequestAutoMerge``) and is idempotent when nothing is armed. That
    is what made this route fail open: on a merge-queue base it succeeds while the
    queued entry stays and still merges, so its exit code is never the whole story
    for a queued PR (#4746). The legacy ``ccr/auto_merge`` REST path answers
    ``404 Not Found`` on every repo, so it stays only as the fallback for runners
    whose GraphQL writes are blocked (#4251).

    The mirror of that trap is the failure this closes (#4788): on a queued PR that
    was never classically armed, ``--disable-auto`` errors and the legacy path
    404s, so both exit codes said "failed" while the dequeue had already proven the
    queue entry gone — and the entry is the thing that merges. Exit codes are
    attempts; the read-back is the verdict.
    """
    proc = run(["gh", "pr", "merge", str(pr), "--repo", repo, "--disable-auto"])
    armed_cleared = proc.returncode == 0
    error = proc.stderr.strip() or proc.stdout.strip()
    if not armed_cleared:
        legacy = run(["gh", "api", "-X", "DELETE", f"repos/{repo}/pulls/{pr}/ccr/auto_merge"])
        armed_cleared = legacy.returncode == 0
        if not armed_cleared:
            error = legacy.stderr.strip() or legacy.stdout.strip() or error
    if not queue_expected:
        return armed_cleared, "" if armed_cleared else error
    queued, node_id, probe_error = _merge_queue_probe(run, repo, pr)
    if queued is None:
        return False, f"merge-queue state unreadable for {repo}#{pr}: {probe_error}"
    if queued:
        attempted, dequeue_error = _try_dequeue_routes(repo, pr, run, node_id=node_id, reason=reason)
        # A failed route is unconfirmed, not conclusive: a 404 says nothing about
        # whether the entry survived, so the read-back decides (#4788).
        queued, _, probe_error = _merge_queue_probe(run, repo, pr)
        if queued is None:
            return False, f"merge-queue read-back unreadable for {repo}#{pr}: {probe_error}"
        if queued:
            return (
                False,
                dequeue_error or f"{repo}#{pr} is still in the merge queue after dequeuePullRequest",
            )
        if attempted:
            _mark_guard_dequeue(repo, pr, reason, run)
    return _confirm_arm_cleared(repo, pr, run, armed_cleared=armed_cleared, route_error=error)


def _confirm_arm_cleared(
    repo: str, pr: int, run: CommandRunner, *, armed_cleared: bool, route_error: str
) -> tuple[bool, str]:
    """Settle the classic arm from GitHub's state once the queue is known clear.

    Pre: the merge-queue entry is proven absent (or was never expected).
    Post: ``True`` only when the arm is cleared by exit code or by an
    ``auto_merge == null`` read-back; an arm still present, or a state GitHub
    would not describe, stays ``False``.
    """
    if armed_cleared:
        return True, ""
    if _auto_merge_present(run, repo, pr) is False:
        return True, ""
    return False, route_error or f"{repo}#{pr} auto-merge state unreadable after the disarm routes failed"


def _disarm_auto_merge(
    repo: str, pr: int, run: CommandRunner, *, queue_expected: bool = False, reason: str = ""
) -> bool:
    disarmed, error = _try_disarm_routes(repo, pr, run, queue_expected=queue_expected, reason=reason)
    if disarmed:
        logger.warning("Disarmed auto-merge on %s#%s before a blocked merge.", repo, pr)
        return True
    logger.warning("Could not disarm auto-merge on %s#%s: %s", repo, pr, error)
    return False


def _stale_approval_reason(verdict: HoldVerdict) -> str:
    """Why an armed PR's approval is stale after a synchronize, or ``""`` (#5126)."""
    if not verdict.head_sha or verdict.pass_head_sha or not verdict.stale_pass_head_sha:
        return ""
    return (
        f"stale exact-head approval at {verdict.stale_pass_head_sha}: "
        f"head synchronized to {verdict.head_sha} with no independent PASS at the new head (#5126)"
    )


def disarm_if_held(repo: str, pr: int, *, runner: CommandRunner | None = None) -> HoldVerdict:
    """Re-check holds on an already-armed PR; disarm when a hold applies (#4315).

    Post: returns the current :func:`evaluate_hold` verdict. When ``held``, one
    disarm is attempted through :func:`_try_disarm_routes`, which also dequeues a
    merge-queue entry and verifies it left (#4746). The marker comment is posted
    only for a disarm that was verified, so a PR still sitting in the queue never
    collects a note telling the next pass that its hold is gone.

    A not-held PR can still carry a stale arm: a synchronize pushed past the
    head its PASS approved, and GitHub keeps the arm (#5126). When the PR is
    armed or queued and its only PASS is pinned to a previous head, disarm it
    and report that stale approval as the hold.
    """
    run = runner or _default_runner
    verdict = evaluate_hold(repo, pr, runner=run)
    reason = _stale_approval_reason(verdict)
    if reason:
        disposition = read_merge_disposition(repo, pr, runner=run)
        if not disposition_cleared(disposition):
            stale = (
                replace(verdict, reasons=(reason, *verdict.reasons))
                if verdict.held
                else replace(
                    verdict,
                    held=True,
                    reasons=(reason,),
                    pass_head_sha="",
                    approval_link="",
                    pass_created_at="",
                    pass_author_login="",
                    pass_author_logins=(),
                )
            )
            if _disarm_auto_merge(repo, pr, run, queue_expected=disposition.in_merge_queue, reason=reason):
                _mark_guard_disarm(repo, pr, reason, run)
            return stale
    if not verdict.held:
        return verdict
    queued = read_merge_disposition(repo, pr, runner=run).in_merge_queue
    if _disarm_auto_merge(repo, pr, run, queue_expected=queued, reason=verdict.describe()):
        _mark_guard_disarm(repo, pr, verdict.describe(), run)
    return verdict


def disarm_if_stale_head(repo: str, pr: int, *, runner: CommandRunner | None = None) -> HoldVerdict:
    """Synchronize hook (#5126): disarm a stale arm left by a head move.

    Same disarm path as :func:`disarm_if_held`, named for the
    ``pull_request: synchronize`` callers that must revoke an arm granted on
    a previous head before the new head merges unreviewed.
    """
    return disarm_if_held(repo, pr, runner=runner)


_MERGE_QUEUE_EVENTS_JQ = (
    '.[] | select(.event == "added_to_merge_queue" or .event == "removed_from_merge_queue") | .event'
)


@dataclass(frozen=True)
class MergeDisposition:
    """Auto-merge arm and merge-queue presence read from GitHub."""

    auto_merge_on: bool
    in_merge_queue: bool


def read_merge_disposition(repo: str, pr: int, *, runner: CommandRunner | None = None) -> MergeDisposition:
    """Read whether ``repo#pr`` is armed and/or in the merge queue.

    Kept separate from :func:`_auto_merge_present` on purpose: this read is the
    caller's *expectation* and fails closed to ``(True, True)`` when GitHub does not
    answer, while ``_auto_merge_present`` settles a disarm and refuses to treat an
    unanswered read as cleared.

    A PR GitHub reports as ``closed`` reports ``(False, False)``: it cannot merge again, so
    there is no arm or queue entry left to remove (#4821). The merge queue keeps
    ``added_to_merge_queue`` in the timeline after it lands a PR, so reading that history as
    live state made an already-merged PR impossible to disarm — the plan still wanted the
    disarm, ``_revalidate_disarm`` could not produce one for a closed PR, and the pass failed
    red on work that had already shipped.
    """
    run = runner or _default_runner
    proc = run(["gh", "api", f"repos/{repo}/pulls/{pr}", "--jq", "[.state, .auto_merge != null] | @tsv"])
    if proc.returncode != 0:
        return MergeDisposition(True, True)
    state, _, auto_raw = proc.stdout.strip().partition("\t")
    state = state.strip().lower()
    if state not in {"open", "closed"}:
        # An answer that is not one of GitHub's two PR states is not an answer: keep the
        # fail-closed expectation instead of reading a mystery value as "already landed".
        return MergeDisposition(True, True)
    if state == "closed":
        return MergeDisposition(False, False)
    auto_on = auto_raw.strip().lower() == "true"
    try:
        events = _gh_lines(
            run,
            [
                # ``_gh_lines`` prepends only ``gh``: without the ``api`` subcommand the CLI
                # rejects the path and the handler below reported a queue entry for every PR.
                "api",
                f"repos/{repo}/issues/{pr}/timeline?per_page=100",
                "--paginate",
                "--jq",
                _MERGE_QUEUE_EVENTS_JQ,
            ],
        )
    except RuntimeError:
        in_mq = True
    else:
        in_mq = bool(events) and events[-1] == "added_to_merge_queue"
    return MergeDisposition(auto_on, in_mq)


def disposition_cleared(disposition: MergeDisposition) -> bool:
    """True when auto-merge is off and the PR is not waiting in the merge queue."""
    return not disposition.auto_merge_on and not disposition.in_merge_queue


def disarm_for_shepherd(
    repo: str,
    pr: int,
    *,
    detail: str = "",
    head_sha: str,
    revalidate: Callable[[], bool],
    runner: CommandRunner | None = None,
) -> tuple[MergeDisposition, MergeDisposition, HoldVerdict]:
    """Disarm with before/after readback for merge-shepherd executor paths (#4618).

    ``main()`` with ``--disarm-if-held`` returns exit code 1 when a hold applies
    even after a successful disarm; callers must not equate that exit code with
    ``disarmed=False``.
    """
    run = runner or _default_runner
    if not check_token_identity(require_app_token=True, runner=run):
        raise RuntimeError("App identity required for disarm")
    before = read_merge_disposition(repo, pr, runner=run)
    verdict = evaluate_hold(repo, pr, runner=run)
    if not head_sha or not revalidate():
        raise RuntimeError("disarm revalidation failed")
    # Reaching this point is the authorization: the planner still wants this PR out of
    # auto-merge at this exact head, whatever the plan reason was. Requiring
    # ``rejected_at_head`` left every requeue-suppression disarm unexecutable, so armed
    # PRs stayed armed (#4251).
    why = verdict.describe() if verdict.held else f"merge shepherd ({detail}){_manual_dequeue_releases(detail)}"
    if before.auto_merge_on or before.in_merge_queue:
        # A queued entry merges on its own, so it is part of the state to clear and
        # the route has to prove it left (#4746). The marker records intent only for
        # a disarm that was verified, and the queue removal carries its reason on
        # its own audit comment (#4784).
        disarmed = _disarm_auto_merge(repo, pr, run, queue_expected=before.in_merge_queue, reason=why)
        if disarmed:
            _mark_guard_disarm(repo, pr, why, run)
    after = read_merge_disposition(repo, pr, runner=run)
    return before, after, verdict


def _mark_guard_disarm(repo: str, pr: int, why: str, run: CommandRunner) -> None:
    """Comment that the guard made this disarm, so it is not read as a reviewer's.

    Without the mark the disarm would hold the PR until the next push, even after
    the hold that caused it is lifted. A failed post is logged, not raised: the
    disarm stands and reads as a hold (fail closed).
    """
    body = (
        f"{GUARD_DISARM_MARKER}\nThe merge guard disarmed auto-merge: {why or 'hold applies'}.\n\n"
        "This disarm is not itself a hold. Arming is possible again once the reason above is resolved."
    )
    proc = run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments", "-f", f"body={body}"])
    if proc.returncode != 0:
        logger.warning("Could not mark the guard disarm on %s#%s: %s", repo, pr, proc.stderr.strip())


def _deletion_reasons(run: CommandRunner, repo: str, pr: int, pull: _PullRequest) -> list[str]:
    """Signal 4: the diff deletes tracked files with no acknowledgement."""
    removed = _gh_lines(
        run,
        [
            "api",
            f"repos/{repo}/pulls/{pr}/files?per_page=100",
            "--paginate",
            "--jq",
            '.[] | select(.status == "removed") | .filename',
        ],
    )
    lowered = {label.lower() for label in pull.labels}
    if not removed or _deletions_acknowledged(lowered, pull.body):
        return []
    sample = ", ".join(removed[:5])
    more = f" (+{len(removed) - 5} more)" if len(removed) > 5 else ""
    return [f"diff deletes {len(removed)} tracked file(s) with no acknowledgement: {sample}{more}"]


def _verdict_from(
    raw: dict[str, Any],
    pull: _PullRequest,
    reasons: list[str],
    pass_head_sha: str = "",
    approval_link: str = "",
    pass_created_at: str = "",
    pass_author_login: str = "",
    stale_pass_head_sha: str = "",
    pass_author_logins: tuple[str, ...] = (),
    pass_at_by_login: tuple[tuple[str, str], ...] = (),
) -> HoldVerdict:
    """Build the verdict, carrying the PR facts later merge steps pin to."""
    head, base = _obj(raw.get("head")), _obj(raw.get("base"))
    head_repo = str(_obj(head.get("repo")).get("full_name") or "").lower()
    base_repo = str(_obj(base.get("repo")).get("full_name") or "").lower()
    return HoldVerdict(
        bool(reasons),
        tuple(reasons),
        head_sha=pull.head_sha,
        base_ref=str(base.get("ref") or ""),
        node_id=str(raw.get("node_id") or ""),
        head_ref=str(head.get("ref") or ""),
        head_in_base_repo=bool(head_repo) and head_repo == base_repo,
        pass_head_sha="" if reasons else pass_head_sha,
        approval_link="" if reasons else approval_link,
        pass_created_at="" if reasons else pass_created_at,
        pass_author_login="" if reasons else pass_author_login,
        pass_author_logins=() if reasons else pass_author_logins,
        pass_at_by_login=() if reasons else pass_at_by_login,
        stale_pass_head_sha=stale_pass_head_sha,
    )


_CLOSING_BOARD_REF = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+(?:(?:[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+)?#(\d+)\b"
)


def _configured_board_issues() -> set[int]:
    """Return the set of active and predecessor coordination board issue numbers."""
    try:
        from coordination.board_pagination import board_config

        _repo, issue, _days, preds = board_config()
        return {issue, *preds}
    except Exception:
        return {3029, 2539, 2851}


def _closing_board_reasons(body: str, board_issues: set[int] | None = None) -> list[str]:
    """Refuse auto-merge if PR body contains Closes/Fixes referencing the coordination board (#4574)."""
    if not body:
        return []
    targets = board_issues if board_issues is not None else _configured_board_issues()
    reasons: list[str] = []
    for match in _CLOSING_BOARD_REF.finditer(body):
        num = int(match.group(1))
        if num in targets:
            reasons.append(
                f"PR body contains closing reference for coordination board RM #{num} "
                f"('{match.group(0).strip()}'); closing the board via PR is forbidden (#4574)"
            )
    return reasons


def evaluate_hold(repo: str, pr: int, *, runner: CommandRunner | None = None) -> HoldVerdict:
    """Decide whether ``repo#pr`` is held back from auto-merge.

    ``repo`` is ``owner/name``. Signals mirror ``Merge-Hold-Guard.yml`` exactly,
    so the arming side and the enforcing side never disagree:

    1. a ``do-not-merge`` or ``blocked`` label
    2. draft state
    3. auto-merge disabled by a non-bot account more recently than the head
       commit — a reviewer said no and nobody has pushed since
    4. the diff deletes tracked files with no acknowledgement
    5. an independent exact-head review is ``FIX-NEEDED`` at the current head, or
       pinned to a SHA the PR never had (a typo cannot be retired by a push)
    6. the PR body references closing the active coordination board

    Fails closed: any error computing the verdict returns ``held=True``.
    """
    run = runner or _default_runner
    try:
        raw = _gh_json(run, ["api", f"repos/{repo}/pulls/{pr}"])
        if not isinstance(raw, dict):
            return HoldVerdict(True, (), error=f"unreadable PR {repo}#{pr}")
        pull = _pull_from(raw, pr)
        lowered = {label.lower() for label in pull.labels}
        reasons = [f"`{label}` label" for label in sorted(lowered & HOLD_LABELS)]
        if pull.draft:
            reasons.append("PR is a draft (mark ready first)")
        reasons += _disarm_reasons(run, repo, pr, pull.head_sha, pull.comment_count)
        reasons += _deletion_reasons(run, repo, pr, pull)
        (
            review_reasons,
            pass_head_sha,
            approval_link,
            pass_created_at,
            pass_author_login,
            stale_pass_head_sha,
            pass_author_logins,
            pass_at_by_login,
        ) = _independent_review_state(run, repo, pr, pull)
        reasons += review_reasons
        reasons += _closing_board_reasons(pull.body)
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError) as exc:
        # Fail closed. An unknown state is not a licence to arm.
        return HoldVerdict(True, (), error=str(exc))
    return _verdict_from(
        raw,
        pull,
        reasons,
        pass_head_sha,
        approval_link,
        pass_created_at,
        pass_author_login,
        stale_pass_head_sha,
        pass_author_logins,
        pass_at_by_login,
    )


def _deletions_acknowledged(lowered_labels: set[str], body: str) -> bool:
    if DELETIONS_ACK_LABEL in lowered_labels:
        return True
    for line in body.splitlines():
        stripped = line.strip().lower()
        if stripped.startswith(DELETIONS_ACK_BODY):
            value = stripped[len(DELETIONS_ACK_BODY) :].strip()
            if value in {"yes", "true"}:
                return True
    return False


def _stored_merge_method(repo: str, pr: int, run: CommandRunner) -> str:
    """Return the auto-merge method GitHub actually stored on ``repo#pr``.

    Used after the REST fallback, whose route may not honour the requested
    method (Codex review on #1937). Returns "" when it cannot be read.
    """
    proc = run(["gh", "api", f"repos/{repo}/pulls/{pr}", "--jq", ".auto_merge.merge_method"])
    return proc.stdout.strip().lower() if proc.returncode == 0 else ""


def _put_body_merge_method(body: str) -> str | None:
    """Return the merge method the REST arm PUT reports it stored (#2001).

    The PUT response (``{"enabled": true, "merge_method": "squash"}``) is
    authoritative and, unlike a later read of the PR, is not blanked when the
    arm enqueues an already-green PR. Returns "" when the body reports the arm
    disabled (forcing a mismatch, so the arm is revoked), and ``None`` when the
    body is not that JSON object, in which case the caller reads the PR.
    """
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or "merge_method" not in data:
        return None
    if data.get("enabled") is not True:
        return ""
    return str(data["merge_method"]).strip().lower()


def _revoke_rest_arm(repo: str, pr: int, run: CommandRunner) -> tuple[str, bool]:
    """Undo a REST arm whose stored method could not be confirmed.

    The PUT already succeeded, so GitHub may still auto-merge the PR with the
    wrong strategy. Returns a message for ``ArmResult.detail``; a failed disarm
    is reported loudly because auto-merge may then still be on. The second item
    is True in exactly that case.

    On a merge-queue base the same PUT puts the PR *in the queue*, so the revoke
    has to expect an entry and prove it left. Passing no ``queue_expected`` here
    was the seam that let a queued PR stay queued after its arm was revoked
    (#4788, the shape Merge Shepherd hit on Tools#6192).
    """
    revoked, err = _try_disarm_routes(
        repo,
        pr,
        run,
        queue_expected=True,
        reason="the REST arm could not be verified (#4788)",
    )
    if revoked:
        logger.warning("Revoked unverified REST auto-merge arm on %s#%s.", repo, pr)
        _mark_guard_disarm(repo, pr, "the REST arm could not be verified", run)
        return "auto-merge revoked", False
    logger.error("Could not revoke REST auto-merge arm on %s#%s: %s", repo, pr, err)
    return (
        f"revoke FAILED ({err}); auto-merge may still be ON and needs manual disarm",
        True,
    )


#: Substring of the 422 GitHub returns when arming a PR that is already mergeable.
CLEAN_STATUS_MARKER = "clean status"


ENQUEUE_MUTATION = (
    "mutation($id: ID!, $oid: GitObjectID!) { enqueuePullRequest(input: "
    "{pullRequestId: $id, expectedHeadOid: $oid}) { mergeQueueEntry { id } } }"
)


def _base_has_merge_queue(repo: str, base: str, run: CommandRunner) -> bool:
    """True if ``base`` carries a ``merge_queue`` rule. Fails closed: any error
    (or an empty base) reads as "queue present"."""
    if not base:
        return True
    try:
        # Paginated: a rule list longer than one page must not hide the queue.
        # Any failure on any page raises, so "no queue" needs every page.
        types = _gh_lines(
            run,
            [
                "api",
                f"repos/{repo}/rules/branches/{base}?per_page=100",
                "--paginate",
                "--jq",
                ".[].type",
            ],
        )
    except (RuntimeError, OSError):
        return True
    return "merge_queue" in {t.strip() for t in types}


def _enqueue_clean_pr(repo: str, pr: int, strategy: str, verdict: HoldVerdict, run: CommandRunner) -> ArmResult:
    """Enqueue an already-clean PR on a merge-queue base via one GraphQL call.

    Never falls back to ``PUT /merge``: that route cannot honour a merge queue.
    """
    hint = (
        f"PR is already clean and the base uses a merge queue; enqueue it with "
        f"`gh pr merge {pr} --repo {repo} --{strategy}` (without any admin bypass)"
    )
    if not verdict.head_sha:
        hold = disarm_if_held(repo, pr, runner=run)
        detail = "enqueue refused: PR head SHA is unknown"
        if hold.held:
            detail = f"{detail} ({hold.describe()})"
        return ArmResult(False, hold, detail)
    if not verdict.node_id:
        return ArmResult(False, verdict, hint)
    hold = disarm_if_held(repo, pr, runner=run)
    if hold.held:
        return ArmResult(False, hold, f"enqueue refused: {hold.describe()}")
    proc = run(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={ENQUEUE_MUTATION}",
            "-f",
            f"id={verdict.node_id}",
            "-f",
            f"oid={verdict.head_sha}",
        ]
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip()
        logger.warning("Enqueue of clean %s#%s failed: %s", repo, pr, err)
        return ArmResult(False, verdict, f"{hint} (enqueue failed: {err})")
    hold_after = disarm_if_held(repo, pr, runner=run)
    if hold_after.held:
        logger.error(
            "IN-FLIGHT HOLD: enqueue of %s#%s completed but %s",
            repo,
            pr,
            hold_after.describe(),
        )
        return ArmResult(
            False,
            hold_after,
            f"IN-FLIGHT HOLD: enqueue completed but {hold_after.describe()}",
            in_flight_hold_after_completion=True,
        )
    logger.info("Enqueued clean %s#%s in the merge queue.", repo, pr)
    return ArmResult(True, verdict, "enqueued in merge queue (PR was already clean)")


#: Queue events whose presence means this head has queue history to judge.
_QUEUE_TIMELINE_EVENTS = frozenset({"added_to_merge_queue", "removed_from_merge_queue"})

_REQUEUE_TIMELINE_JQ = (
    '.[] | select(.event == "added_to_merge_queue" or .event == "removed_from_merge_queue") '
    '| "\\(.created_at)\\t\\(.event)\\t\\(.reason // "")\\t\\(.actor.login // "")"'
)

#: Public spelling of the rich queue-timeline read for sibling CLIs.
QUEUE_TIMELINE_JQ = _REQUEUE_TIMELINE_JQ

#: The #4994 stop: a single bot ejection of this head exhausts the budget.
QUEUE_EJECTION_STOP = "ejection_cap_unchanged_head"

#: Where the arm-refusals ledger lives; unset means "no persisted memory".
AUTO_ARM_REFUSALS_ENV = "AUTO_ARM_REFUSALS_PATH"

#: Login family of GitHub's merge-queue App (``github-merge-queue[bot]``).
_MERGE_QUEUE_BOT = "github-merge-queue"

#: Removal reasons that are not the queue rejecting the head. Mirrors the
#: canonical shepherd sets; the imported evaluator is authoritative when the
#: backend package is present, these only keep a vendored copy honest.
_NOT_A_BOT_EJECTION = frozenset({"merged", "already_merged", "queue_cleared", "roll_back"})
_MANUAL_REMOVAL_REASONS = frozenset({"dequeued", "manual", "manual_dequeue", "manually_removed"})
_RETRY_AUTHORIZERS = frozenset({"dieterolson", "d-sorggeneralagent"})
_RETRY_PHRASES = (
    "authorized retry",
    "re-queue authorized",
    "requeue authorized",
    "transient failure verified",
)


def _merge_shepherd_symbol(name: str, module: str = "merge_shepherd") -> Any | None:
    """Load one evaluator symbol from ``backend/coordination/<module>.py`` when present.

    Same optional-backend posture as :func:`_import_arm_cap_module`: a vendored
    copy without the backend package returns ``None`` and the gate stands down,
    so arming never becomes worse than it was before #4784.
    """
    backend = Path(__file__).resolve().parents[1] / "backend"
    if not backend.is_dir():
        return None
    path = str(backend)
    if path not in sys.path:
        sys.path.insert(0, path)
    try:
        loaded = importlib.import_module(f"coordination.{module}")
    except ImportError:
        return None
    return getattr(loaded, name, None)


def _requeue_evidence_evaluator() -> Callable[..., tuple[bool, str]] | None:
    """The canonical #4678 evaluator, or ``None`` when the backend is absent."""
    return _merge_shepherd_symbol("has_deterministic_failure_or_unauthorized_requeue")


def _ejection_stop_evaluator() -> Callable[..., str] | None:
    """The canonical #4976 same-head ejection stop, or ``None`` when unavailable."""
    return _merge_shepherd_symbol("same_head_ejection_stop")


def _superseding_pass_at(pass_created_at: str, *, now: datetime | None = None, pass_author_login: str = "") -> str:
    """The #4831 supersession stamp the canonical evaluator expects, or ``""``.

    Pre: ``pass_created_at`` is the UTC stamp of the independent exact-head PASS
    the verdict certified for this head (``HoldVerdict.pass_created_at``), empty
    when the head has none.
    Post: a second-precision ``Z`` stamp, or ``""`` when the PASS is absent,
    unparseable, naive, or older than the shepherd's review-pass TTL — an expired
    approval supersedes no dequeue, and the backend rule is imported rather than
    restated so the guard and the planner can never disagree (#4831).
    """
    if not pass_created_at:
        return ""
    _repo_root_on_path()
    from shared_scripts.independent_exact_head_review import is_shared_reviewer_login  # noqa: PLC0415

    if is_shared_reviewer_login(pass_author_login):
        return ""
    try:
        from coordination.merge_shepherd_exact_head import (  # noqa: PLC0415
            DEFAULT_REVIEW_PASS_TTL_HOURS,
            utc_stamp,
        )
    except ImportError:
        return ""
    stamp = utc_stamp(pass_created_at)
    if not stamp:
        return ""
    clock = now if now is not None else datetime.now(UTC)
    age = clock - datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return stamp if age <= timedelta(hours=max(1, DEFAULT_REVIEW_PASS_TTL_HOURS)) else ""


def _login_family(login: str) -> str:
    """One App account across API shapes: lowercased, ``[bot]`` suffix dropped."""
    return str(login).strip().casefold().removesuffix("[bot]")


def _is_queue_bot(actor: str) -> bool:
    """True when ``actor`` is GitHub's merge-queue App in any API shape."""
    return _login_family(actor) == _MERGE_QUEUE_BOT


def _on_unchanged_head(created_at: str, head_committed_at: str) -> bool:
    """True unless ``created_at`` is demonstrably older than this head's arrival.

    Missing stamps count as current, matching the canonical shepherd rule: a
    failed read must not spend an ejection the timeline actually recorded.
    """
    if head_committed_at and created_at and created_at <= head_committed_at:
        return False
    return True


def _bot_ejections_of_head(events: Sequence[Mapping[str, Any]], *, head_committed_at: str) -> list[Mapping[str, Any]]:
    """The merge-queue bot's counted removals of the current head, oldest first.

    Pre: ``events`` are parsed queue timeline rows (``createdAt``, ``event``,
    ``reason``, ``actor``).
    Post: only ``removed_from_merge_queue`` rows attributed to
    ``github-merge-queue[bot]`` with a real, non-manual, non-neutral reason and
    a stamp newer than this head's arrival. Everything else — adds, human
    dequeues, ``merged``/``queue_cleared``, blank reasons — is not the queue
    rejecting this head and never spends the #4994 budget.
    """
    counted: list[Mapping[str, Any]] = []
    for event in events or ():
        if not isinstance(event, Mapping):
            continue
        if str(event.get("event") or "") != "removed_from_merge_queue":
            continue
        if not _is_queue_bot(str(event.get("actor") or "")):
            continue
        reason = str(event.get("reason") or "").casefold()
        if not reason or reason in _NOT_A_BOT_EJECTION or reason in _MANUAL_REMOVAL_REASONS:
            continue
        created_at = str(event.get("createdAt") or "")
        if not created_at or not _on_unchanged_head(created_at, head_committed_at):
            continue
        counted.append(event)
    return counted


def _local_ejection_stop(ejections: Sequence[Mapping[str, Any]], comments: Sequence[Mapping[str, Any]]) -> str:
    """Cap-1 fallback for a vendored copy without ``backend/coordination``.

    Pre: ``ejections`` already passed :func:`_bot_ejections_of_head`.
    Post: :data:`QUEUE_EJECTION_STOP` unless an owner retry comment postdates the
    newest ejection, exactly as the canonical evaluator decides it.
    """
    latest = max(str(event.get("createdAt") or "") for event in ejections)
    for comment in comments or ():
        if not isinstance(comment, Mapping):
            continue
        created_at = str(comment.get("createdAt") or comment.get("created_at") or "")
        body = str(comment.get("body") or "").casefold()
        author = str(_obj(comment.get("author")).get("login") or "")
        if not author:
            author = str(_obj(comment.get("user")).get("login") or "")
        if _login_family(author) not in _RETRY_AUTHORIZERS:
            continue
        if not any(phrase in body for phrase in _RETRY_PHRASES):
            continue
        if created_at > latest:
            return ""
    return QUEUE_EJECTION_STOP


def queue_ejection_stop(
    timeline_events: Sequence[Mapping[str, Any]],
    comments: Sequence[Mapping[str, Any]] = (),
    *,
    head_committed_at: str = "",
) -> str:
    """The #4994 stop: one bot ejection of this unchanged head blocks the requeue.

    Pre: ``timeline_events`` are queue timeline rows carrying ``createdAt``,
    ``event``, ``reason`` and ``actor`` (the rich timeline read); ``comments``
    are the PR's comment rows; ``head_committed_at`` is the GitHub-side arrival
    of the current head, empty when unknown (fail closed).
    Post: :data:`QUEUE_EJECTION_STOP` when at least one counted
    ``github-merge-queue[bot]`` removal of this head exists and no owner retry
    authorization postdates it; ``""`` otherwise. Human dequeues, adds, merged
    or ``queue_cleared`` removals and events from an older head never count.
    """
    ejections = _bot_ejections_of_head(timeline_events, head_committed_at=head_committed_at)
    if not ejections:
        return ""
    evaluate = _ejection_stop_evaluator()
    if evaluate is None:
        return _local_ejection_stop(ejections, comments)
    try:
        return evaluate(ejections, comments, head_committed_at=head_committed_at, ejections_cap=1) or ""
    except (TypeError, ValueError, KeyError):
        return ""


def _refusals_path(path: Path | str | None = None) -> Path | None:
    """The ledger to read or write, or ``None`` when the environment has none."""
    if path is not None:
        return Path(path)
    configured = os.environ.get(AUTO_ARM_REFUSALS_ENV, "").strip()
    return Path(configured) if configured else None


def _atomic_write_json(path: Path, payload: Any) -> bool:
    """Replace ``path`` with ``payload`` atomically; never leave a temp file.

    Post: True only after ``os.replace`` published a fully flushed file. Any
    failure removes the temp file and returns False, leaving the old ledger as
    it was — a half-written refusal ledger reads as "not recorded", which would
    let the same head back into the queue.
    """
    tmp_name = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(  # noqa: SIM115 - closed below
            "w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        )
        tmp_name = handle.name
        with handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        return True
    except (OSError, TypeError, ValueError):
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return False


def _ledger_row_matches(row: Any, repo: str, pr: int, head_sha: str) -> bool:
    """True when one ledger row is the same ``repo#pr@head`` refusal."""
    if not isinstance(row, Mapping):
        return False
    try:
        row_pr = int(row.get("pr") or 0)
    except (TypeError, ValueError):
        return False
    return (
        str(row.get("repo") or "").casefold() == repo.casefold()
        and row_pr == int(pr)
        and str(row.get("head_sha") or "").casefold()[:12] == head_sha.casefold()[:12]
    )


def record_queue_ejection(
    repo: str,
    pr: int,
    *,
    head_sha: str,
    ejected_at: str,
    reason: str,
    path: Path | str | None = None,
) -> bool:
    """Persist one observed queue ejection to the arm-refusals ledger (#4994).

    Pre: ``head_sha`` is the head the queue rejected and ``ejected_at`` the
    timeline stamp of that removal; ``path`` overrides
    ``AUTO_ARM_REFUSALS_PATH``.
    Post: True when a new row carrying ``repo``, ``pr``, ``head_sha``,
    ``reason``, ``ejected_at`` and ``recorded_at`` was atomically written. Both
    ledger shapes are honoured — a keyed ``repo#pr@sha12`` object and a
    ``{"refusals": [...]}`` list. A missing ledger starts a keyed one; an
    existing key or equivalent row leaves the file byte-for-byte untouched and
    returns False; an unconfigured path writes nothing and returns False.
    """
    ledger = _refusals_path(path)
    if ledger is None or not head_sha:
        return False
    row = {
        "repo": repo,
        "pr": int(pr),
        "head_sha": head_sha,
        "reason": str(reason),
        "ejected_at": str(ejected_at),
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    data: Any = {}
    if ledger.exists():
        try:
            data = json.loads(ledger.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
    if isinstance(data, list):
        if any(_ledger_row_matches(item, repo, pr, head_sha) for item in data):
            return False
        data.append(row)
        return _atomic_write_json(ledger, data)
    if not isinstance(data, dict):
        return False
    refusals = data.get("refusals")
    if isinstance(refusals, list):
        if any(_ledger_row_matches(item, repo, pr, head_sha) for item in refusals):
            return False
        refusals.append(row)
        return _atomic_write_json(ledger, data)
    if f"{repo}#{int(pr)}@{head_sha[:12]}" in data:
        return False
    if any(_ledger_row_matches(item, repo, pr, head_sha) for item in data.values()):
        return False
    data[f"{repo}#{int(pr)}@{head_sha[:12]}"] = row
    return _atomic_write_json(ledger, data)


def ledger_refusal_reason(repo: str, pr: int, head_sha: str, *, path: Path | str | None = None) -> str:
    """The stop recorded in the ledger for exactly this head, else ``""``.

    Pre: ``head_sha`` is the PR's current head.
    Post: :data:`QUEUE_EJECTION_STOP` when either ledger shape already records a
    refusal for ``repo#pr`` at this head; ``""`` for a missing, unreadable or
    corrupt ledger, or for any other head. Callers that cannot read the live
    timeline (``safe_arm_pr.py``) rely on this to block an ejected unchanged
    head; a new head pushes past it because the SHA no longer matches.
    """
    ledger = _refusals_path(path)
    if ledger is None or not head_sha:
        return ""
    try:
        data = json.loads(ledger.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if isinstance(data, dict):
        refusals = data.get("refusals")
        rows = refusals if isinstance(refusals, list) else list(data.values())
    elif isinstance(data, list):
        rows = data
    else:
        return ""
    if any(_ledger_row_matches(row, repo, pr, head_sha) for row in rows):
        return QUEUE_EJECTION_STOP
    return ""


def parse_queue_timeline(lines: Sequence[str]) -> list[dict[str, str]]:
    """Parsed rich timeline rows (``createdAt``/``event``/``reason``/``actor``)."""
    events: list[dict[str, str]] = []
    for line in lines:
        cols = line.split("\t")
        if len(cols) < 2 or cols[1] not in _QUEUE_TIMELINE_EVENTS:
            continue
        events.append(
            {
                "createdAt": cols[0],
                "event": cols[1],
                "reason": cols[2] if len(cols) > 2 else "",
                "actor": cols[3] if len(cols) > 3 else "",
            }
        )
    return events


def _comment_rows(comments: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """REST comment payloads as the ``createdAt``/``body``/``author`` rows the stop reads."""
    return [
        {
            "createdAt": str(comment.get("created_at") or ""),
            "body": str(comment.get("body") or ""),
            "author": {"login": str(_obj(comment.get("user")).get("login") or "")},
        }
        for comment in comments
    ]


def queue_ejection_refusal(
    repo: str,
    pr: int,
    *,
    head_sha: str = "",
    runner: CommandRunner | None = None,
    record: bool = True,
    events: Sequence[Mapping[str, Any]] | None = None,
    comments: Sequence[Mapping[str, Any]] | None = None,
    head_committed_at: str | None = None,
    path: Path | str | None = None,
) -> str:
    """Block a requeue of a head the merge queue already ejected, and record it.

    Pre: ``head_sha`` may be empty, in which case the current head is read;
    ``events``/``comments``/``head_committed_at`` let a caller that already read
    them avoid duplicate API calls.
    Post: ``""`` when this head is requeueable; :data:`QUEUE_EJECTION_STOP`
    when the ledger already records it or the live timeline shows a counted
    bot ejection. Every observed ejection is persisted before returning (unless
    ``record`` is False), so later callers see it in the ledger even if their
    own timeline read fails. Read failures return ``""`` so a transient API
    error never invents a hold.
    """
    run = runner or _default_runner
    sha = head_sha or _current_head_sha(repo, pr, run)
    if not sha:
        return ""
    if ledger_refusal_reason(repo, pr, sha, path=path):
        return QUEUE_EJECTION_STOP
    try:
        if events is None:
            lines = _gh_lines(
                run,
                [
                    "api",
                    f"repos/{repo}/issues/{pr}/timeline?per_page=100",
                    "--paginate",
                    "--jq",
                    _REQUEUE_TIMELINE_JQ,
                ],
            )
            events = parse_queue_timeline(lines)
        if comments is None:
            comments = _comment_rows(_issue_comments(run, repo, pr))
        if head_committed_at is None:
            head_committed_at = _head_arrival(run, repo, pr, sha)
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return ""
    arrived = head_committed_at or ""
    stop = queue_ejection_stop(events, comments, head_committed_at=arrived)
    if not stop:
        return ""
    if record:
        ejections = _bot_ejections_of_head(events, head_committed_at=arrived)
        latest = max(ejections, key=lambda event: str(event.get("createdAt") or ""))
        record_queue_ejection(
            repo,
            pr,
            head_sha=sha,
            ejected_at=str(latest.get("createdAt") or ""),
            reason=str(latest.get("reason") or ""),
            path=path,
        )
    return stop


def _passes_answer_named_dequeues(
    events: Sequence[Mapping[str, str]],
    pass_author_logins: Sequence[str],
    pass_at_by_login: Sequence[tuple[str, str]] | None = None,
) -> bool:
    """Whether the eligible PASSes answer every manual dequeue that names an actor.

    Pre: ``events`` are the parsed re-queue timeline rows (createdAt/event/reason/actor);
    ``pass_author_logins`` are the logins of every eligible independent PASS at the
    head, empty when the caller cannot name one. ``pass_at_by_login`` optionally
    carries each such PASS's (login, created_at) (#5653 review).
    Post: True when every named manual dequeue's actor is among those logins, when
    no removal row exists, or when no PASS login is known. False means a named
    reviewer pulled this unchanged head out of the queue and that reviewer has not
    approved it — their veto is unresolved, and #4778's rule ("another reviewer's
    approval answers nothing") forbids supersession. Checking every eligible PASS
    login (not only the latest) keeps the dequeuer's own later reapproval from
    being displaced by another App's still-later PASS (#5644 item 4); it never
    lets a PASS answer a dequeue by a different reviewer who never reapproved.
    When stamps are supplied, the dequeuer's own PASS must also postdate that
    dequeue: a PASS filed before the dequeue was withdrawn by it, so the
    dequeuer's earlier PASS plus another App's later PASS answers nothing
    (#5653 review). The PASS must also survive the #4831 TTL
    (:func:`_superseding_pass_at`): an expired reapproval supersedes no
    dequeue, and a fresh PASS from a third App does not revive it (#5653
    review 6577428871). Both stamps are parsed with ``parse_utc_stamp``;
    an unparseable stamp on either side answers nothing (fail closed).
    Callers that supply logins without stamps keep the
    login-only check. A removal row with a blank ``reason`` is also False:
    GitHub's REST timeline reports ``reason: null`` for removals (#6012,
    RD #5032), and an unattributed dequeue is nobody's question to answer
    (#4778), so no PASS releases it. When the canonical reason set cannot be
    read the gate stands down, matching the evaluator-absent posture below.
    """
    authors = {_login_family(login) for login in pass_author_logins}
    authors.discard("")
    stamps_by_family: dict[str, list[str]] = {}
    if pass_at_by_login is not None:
        for login, stamp in pass_at_by_login:
            family = _login_family(login)
            if family and stamp:
                stamps_by_family.setdefault(family, []).append(stamp)
                authors.add(family)
    if not authors:
        return True
    manual = _merge_shepherd_symbol("_MANUAL_DEQUEUE_REASONS")
    if not isinstance(manual, (frozenset, set, tuple, list)):
        return True
    reasons = {str(row).casefold() for row in manual}
    for event in events:
        event_type = str(event.get("event", "")).casefold()
        if event_type and event_type != "removed_from_merge_queue":
            continue
        reason = str(event.get("reason", "")).casefold()
        if not reason:
            return False
        if reason not in reasons:
            continue
        actor = _login_family(str(event.get("actor", "")))
        if actor and actor not in authors:
            return False
        if pass_at_by_login is not None:
            _repo_root_on_path()
            from shared_scripts.independent_exact_head_review import parse_utc_stamp  # noqa: PLC0415

            dequeued_at = parse_utc_stamp(str(event.get("createdAt", "")))
            candidates = stamps_by_family.get(actor, []) if actor else [s for v in stamps_by_family.values() for s in v]
            if dequeued_at is None or not any(
                _superseding_pass_at(stamp) and (parsed := parse_utc_stamp(stamp)) is not None and parsed > dequeued_at
                for stamp in candidates
            ):
                return False
    return True


def _manual_dequeue_releases(reason: str) -> str:
    """`` <accepted releases>`` for a manual-dequeue ``reason``, else ``""`` (#5351)."""
    if not reason.startswith("manual_dequeue"):
        return ""
    text = _merge_shepherd_symbol("MANUAL_DEQUEUE_RELEASES", "merge_shepherd_requeue")
    return f". {text}" if text else ""


def _owner_release_at(run: CommandRunner, repo: str, pr: int, comment_rows: Sequence[Mapping[str, Any]]) -> str:
    """The shepherd's owner-release stamp from REST reviews and comments, or ``""``.

    Post: ready-for-review events are not read here, so a PR released only by one is
    refused rather than guessed. Unreadable reviews release nothing (fail closed).
    """
    release_at = _merge_shepherd_symbol("owner_release_at_from_node", "merge_shepherd_requeue")
    if release_at is None:
        return ""
    try:
        reviews = _pr_reviews(run, repo, pr)
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        reviews = []
    review_rows = [
        {"state": row.get("state"), "submittedAt": row.get("submitted_at"), "author": _obj(row.get("user"))}
        for row in reviews
    ]
    return str(release_at({"reviews": {"nodes": review_rows}, "comments": {"nodes": list(comment_rows)}}))


def _shepherd_would_dequeue(
    run: CommandRunner,
    repo: str,
    pr: int,
    events: Sequence[Mapping[str, str]],
    comment_rows: Sequence[Mapping[str, Any]],
    *,
    head_committed_at: str,
    pass_at: str,
) -> bool:
    """True when the shepherd's own rule still holds a manual dequeue of this head (#5351).

    Pre: ``events`` and ``comment_rows`` are the rows :func:`requeue_suppression_reason`
    read; ``pass_at`` is the TTL-checked stamp of the independent PASS.
    Post: False without a backend. The owner's reviews are read only when nothing else
    released the dequeue, so an ordinary arm costs no extra call.
    """
    unreleased = _merge_shepherd_symbol("manual_dequeue_unreleased", "merge_shepherd_requeue")
    if unreleased is None:
        return False
    evidence = {
        "head_committed_at": head_committed_at,
        "removals": [
            (event["createdAt"], event["reason"].casefold())
            for event in events
            if event["event"] == "removed_from_merge_queue"
        ],
        "comments": [(str(row["createdAt"]), str(row["author"]["login"]), str(row["body"])) for row in comment_rows],
        "superseding_pass_at": pass_at,
    }
    if not unreleased(**evidence):
        return False
    return bool(unreleased(**evidence, owner_release_at=_owner_release_at(run, repo, pr, comment_rows)))


def _record_bot_ejection(repo: str, pr: int, head_sha: str, events: Sequence[Mapping[str, str]], arrived: str) -> None:
    """Record the latest counted ejection of this head in the arm-refusals ledger.

    Recorded even when the #4678 gate is the reason reported: the next caller
    may not be able to read the live timeline at all.
    """
    ejections = _bot_ejections_of_head(events, head_committed_at=arrived)
    latest = max(ejections, key=lambda event: str(event.get("createdAt") or ""))
    record_queue_ejection(
        repo,
        pr,
        head_sha=head_sha,
        ejected_at=str(latest.get("createdAt") or ""),
        reason=str(latest.get("reason") or ""),
    )


def _dequeue_supersession_stamp(
    events: Sequence[Mapping[str, str]],
    *,
    superseding_pass_at: str,
    pass_author_login: str = "",
    pass_author_logins: Sequence[str] | None = None,
    pass_at_by_login: Sequence[tuple[str, str]] | None = None,
) -> tuple[str, str]:
    """(gate stamp, shepherd stamp) for a manual-dequeue supersession (#5644 item 4).

    The gate stamp is blanked unless the eligible PASS logins answer every named
    dequeue; the shepherd stamp keeps the raw PASS stamp, as before. When
    ``pass_at_by_login`` stamps are supplied they also gate (see
    ``_passes_answer_named_dequeues``); otherwise the login-only check applies.
    """
    stamp = shepherd_stamp = _superseding_pass_at(superseding_pass_at, pass_author_login=pass_author_login)
    answer_logins = (
        tuple(pass_author_logins)
        if pass_author_logins is not None
        else ((pass_author_login,) if pass_author_login else ())
    )
    if stamp and not _passes_answer_named_dequeues(events, answer_logins, pass_at_by_login):
        stamp = ""
    return stamp, shepherd_stamp


def requeue_suppression_reason(
    repo: str,
    pr: int,
    *,
    head_sha: str,
    runner: CommandRunner | None = None,
    superseding_pass_at: str = "",
    pass_author_login: str = "",
    pass_author_logins: Sequence[str] | None = None,
    pass_at_by_login: Sequence[tuple[str, str]] | None = None,
) -> str:
    """Why the fleet's #4678 gate forbids re-queuing ``repo#pr``'s unchanged head.

    Pre: ``head_sha`` is the PR's current head; empty suppresses nothing.
    ``superseding_pass_at`` is the UTC stamp of a verified independent PASS at
    that head; a stamp that postdates the newest manual dequeue makes that hold
    stale (#4831) and is passed through the same freshness rule the planner uses.
    ``pass_author_login`` names who filed that PASS: since #4972 the stamp only
    supersedes a manual dequeue that names no actor or names the PASS author's own
    App account, so a reviewer's dequeue of an unchanged head stays an unresolved
    veto no other reviewer's approval answers (#4778). ``pass_author_logins``
    (#5644 item 4) carries every eligible PASS login; see ``_dequeue_supersession_stamp``.
    Post: a non-empty return is one of the canonical evaluator's reasons
    (``unarmed_owner_direction``, ``deterministic_failure_unchanged_head``,
    ``manual_dequeue_without_authorization``) or the #4976/#4994 same-head
    ejection stop (``ejection_cap_unchanged_head``), all anchored to this head.
    A head the ledger already records is refused before any live read, so the
    callers that only share the ledger block it even when ``gh`` is failing.
    A PASS from the shared general App supersedes no dequeue: that login does not prove
    which reviewer changed their mind, and the shepherd would undo the arm (#5615).
    When the evidence cannot be read and the ledger is silent, ``""`` is
    returned: this gate never blocks an arm its callers made before #4784, and
    never invents a hold from a failed read. When both the #4678 evaluator and
    the ejection stop fire, the more specific #4678 reason is reported while
    the ejection is still recorded. A manual dequeue the shepherd's own rule still
    holds is refused as ``manual_dequeue_without_authorization`` even when the #4678
    evaluator accepts the retry note, so no arm is granted that the shepherd undoes (#5351).
    """
    if not head_sha:
        return ""
    if ledger_refusal_reason(repo, pr, head_sha):
        return QUEUE_EJECTION_STOP
    run = runner or _default_runner
    try:
        lines = _gh_lines(
            run,
            [
                "api",
                f"repos/{repo}/issues/{pr}/timeline?per_page=100",
                "--paginate",
                "--jq",
                _REQUEUE_TIMELINE_JQ,
            ],
        )
        arrived = _head_arrival(run, repo, pr, head_sha)
        comments = _issue_comments(run, repo, pr)
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return ""
    events = parse_queue_timeline(lines)
    comment_rows = _comment_rows(comments)
    bot_stop = queue_ejection_stop(events, comment_rows, head_committed_at=arrived)
    if bot_stop:
        _record_bot_ejection(repo, pr, head_sha, events, arrived)
    evaluate = _requeue_evidence_evaluator()
    if evaluate is not None:
        stamp, shepherd_stamp = _dequeue_supersession_stamp(
            events,
            superseding_pass_at=superseding_pass_at,
            pass_author_login=pass_author_login,
            pass_author_logins=pass_author_logins,
            pass_at_by_login=pass_at_by_login,
        )
        try:
            suppressed, reason = evaluate(
                events,
                comment_rows,
                head_sha=head_sha,
                head_committed_at=arrived,
                superseding_pass_at=stamp,
            )
        except (TypeError, ValueError, KeyError):
            return ""
        if suppressed:
            return reason
        if _shepherd_would_dequeue(
            run, repo, pr, events, comment_rows, head_committed_at=arrived, pass_at=shepherd_stamp
        ):
            return "manual_dequeue_without_authorization"
    if bot_stop:
        return bot_stop
    stop = _ejection_stop_evaluator()
    if stop is None:
        return ""
    try:
        return stop(events, comment_rows, head_committed_at=arrived) or ""
    except (TypeError, ValueError, KeyError):
        return ""


def _requeue_suppression_refusal(repo: str, pr: int, verdict: HoldVerdict, run: CommandRunner) -> str:
    """The ``ArmResult.detail`` when #4678 forbids this arm, else ``""``."""
    # The newest PASS that proves its reviewer, so a later shared-login PASS cannot
    # displace the dequeuer's own reapproval (#5615). Without one, the governing PASS.
    login, stamp = next(iter(verdict.pass_at_by_login), (verdict.pass_author_login, verdict.pass_created_at))
    reason = requeue_suppression_reason(
        repo,
        pr,
        head_sha=verdict.head_sha,
        runner=run,
        superseding_pass_at=stamp,
        pass_author_login=login,
        pass_author_logins=verdict.pass_author_logins,
        pass_at_by_login=verdict.pass_at_by_login or None,
    )
    if not reason:
        return ""
    return (
        f"{REQUEUE_SUPPRESSED_PREFIX} (#4678): {reason}; the queue rejected this unchanged head "
        f"{verdict.head_sha[:12]} and no owner retry authorization supersedes it"
        f"{_manual_dequeue_releases(reason)}"
    )


def arm_auto_merge(
    repo: str,
    pr: int,
    *,
    strategy: str = "squash",
    delete_branch: bool = False,
    match_head_commit: str = "",
    require_pass: bool = False,
    runner: CommandRunner | None = None,
) -> ArmResult:
    """Arm auto-merge on ``repo#pr`` unless a reviewer has held it back.

    This is the ONLY sanctioned way for fleet automation to arm auto-merge.
    Calling ``gh pr merge --auto`` directly bypasses the reviewer's decision and
    is what this module exists to stop.

    Preconditions: ``repo`` is ``owner/name``; ``strategy`` is squash, merge or
    rebase. Postcondition: no arm call of any kind (GraphQL or REST) is made
    unless :func:`evaluate_hold` returned not-held. If the GraphQL arm fails
    with the Claude Code cloud "GraphQL is not available" 403 (and only that),
    exactly one fallback ``PUT repos/{repo}/pulls/{pr}/ccr/auto_merge`` is made,
    and it is reported as armed only if the merge method GitHub stored equals
    ``strategy``; otherwise the arm is revoked with a ``DELETE`` on the same
    route, and a failed revoke is reported in the detail. If that PUT is refused
    with the "clean status" 422 (PR already mergeable), the arm is reported as
    refused: arm-only policy (#4249) never makes a direct ``PUT .../merge``,
    GraphQL ``mergePullRequest`` or ``enqueuePullRequest`` from this function.

    Head pin (#4249 B-02): the arm carries ``--match-head-commit`` set to the
    head the hold verdict was computed against, so GitHub refuses it if the head
    moved. A caller's ``match_head_commit`` must name that same head. With
    ``require_pass`` no arm is attempted unless an independent PASS is recorded
    at that head; without it a missing PASS only sets ``pass_missing``. On the
    protected fleet mains (UpstreamDrift / Runner_Dashboard /
    Repository_Management, see :data:`PASS_GATE_REPO_SLUGS`) the PASS
    requirement is forced on regardless of the caller (#4976).

    Re-queue suppression (#4678 enforcement extended by #4784 and #4976): an arm
    is also refused while the canonical evaluator reports the unchanged head
    suppressed — an unauthorized manual dequeue, a head-anchored
    deterministic-failure note, an owner unarmed direction, or a head that has
    already spent its bounce budget on two queue ejections. Every guard-based arm
    caller (``--arm``, staff_pr_hygiene rearm, merge shepherd) inherits that gate
    here, and ``enqueue_stalled_pr`` enforces the same suppression directly;
    unreadable evidence stands the gate down. A fresh
    independent PASS the verdict certifies at the head supersedes a stale manual
    dequeue (#4831); since #4972 it only answers a dequeue that names the PASS
    author's own App account, so a named reviewer's dequeue of an unchanged head
    blocks merge-queue admission until that reviewer approves or the owner
    authorizes a retry. It never overrules an owner unarmed instruction or a
    deterministic merge-group failure.
    """
    run = runner or _default_runner
    verdict = disarm_if_held(repo, pr, runner=run)
    if verdict.held:
        logger.warning("Refusing to arm auto-merge on %s#%s: %s", repo, pr, verdict.describe())
        return ArmResult(False, verdict, "held")
    if pass_gate_required(repo, verdict.base_ref):
        require_pass = True
    refusal = _pin_refusal(verdict, match_head_commit, require_pass=require_pass)
    if refusal:
        logger.warning("Refusing to arm auto-merge on %s#%s: %s", repo, pr, refusal)
        return ArmResult(False, verdict, refusal)
    suppressed = _requeue_suppression_refusal(repo, pr, verdict, run)
    if suppressed:
        logger.warning("Refusing to arm auto-merge on %s#%s: %s", repo, pr, suppressed)
        return ArmResult(False, verdict, suppressed)
    pre_head = _pre_head_approval_refusal(repo, pr, verdict, run)
    if pre_head:
        logger.warning("Refusing to arm auto-merge on %s#%s: %s", repo, pr, pre_head)
        return ArmResult(False, verdict, pre_head)
    logger.info("approval_link: %s", verdict.approval_link)
    result = _arm_pinned(repo, pr, strategy, delete_branch, verdict, run)
    if (result.armed or result.merged) and not verdict.pass_head_sha:
        return replace(result, pass_missing=True)
    return result


def _pre_head_approval_refusal(repo: str, pr: int, verdict: HoldVerdict, run: CommandRunner) -> str:
    """Why the PASS behind ``verdict`` may not bind the head it is pinned to, or ``""`` (#4251).

    Pre: ``verdict`` is not held. A verdict carrying no PASS at its head is already answered by
    :func:`_pin_refusal` whenever a PASS is required, so this gate reads only the approval the
    review state actually accepted.
    Post: ``""`` only when the approval postdates the head commit's committer date.
    Fail closed (Barb matrix (a)): a PASS with a missing/unparseable stamp, or an
    unreadable commit-history read, refuses rather than silently allowing the arm.
    Otherwise a ``REFUSED pre_head_approval:`` reason, because GitHub re-binds a
    review's ``commit_id`` to the current head and would otherwise arm a commit
    no reviewer was shown. No verified distinct reviewed revision is available
    on this seam, so the identical-tree exception is not inferred from stamps.
    """
    if not verdict.pass_head_sha:
        return ""
    _repo_root_on_path()
    from shared_scripts.approval_head_freshness import (  # noqa: PLC0415
        REFUSAL_PREFIX,
        commit_facts,
        pre_head_approval_reason,
    )
    from shared_scripts.independent_exact_head_review import parse_utc_stamp  # noqa: PLC0415

    if parse_utc_stamp(verdict.pass_created_at) is None:
        return f"{REFUSAL_PREFIX} approval stamp is missing or unreadable"
    try:
        rows = _commit_rows(run, repo, pr)
    except (RuntimeError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return f"{REFUSAL_PREFIX} commit history is unreadable"
    head = verdict.head_sha or verdict.pass_head_sha
    return pre_head_approval_reason(commit_facts(rows), head, verdict.pass_created_at)


def _pin_refusal(verdict: HoldVerdict, match_head_commit: str, *, require_pass: bool) -> str:
    """Why a not-held PR still may not be armed at its evaluated head, or ``""``."""
    _repo_root_on_path()
    from shared_scripts.independent_exact_head_review import head_sha_matches  # noqa: PLC0415

    if not verdict.head_sha:
        return "PR head SHA is unknown; the arm cannot be pinned to a head"
    wanted = match_head_commit.strip()
    if wanted and not head_sha_matches(wanted, verdict.head_sha):
        return f"head moved (expected {wanted}, evaluated {verdict.head_sha})"
    if require_pass and not verdict.pass_head_sha:
        return f"no independent PASS recorded at head {verdict.head_sha}"
    return ""


def _arm_pinned(
    repo: str, pr: int, strategy: str, delete_branch: bool, verdict: HoldVerdict, run: CommandRunner
) -> ArmResult:
    """Arm a not-held PR, pinned to ``verdict.head_sha`` (see :func:`arm_auto_merge`)."""
    cmd = ["gh", "pr", "merge", str(pr), "--repo", repo, f"--{strategy}", "--auto"]
    cmd += ["--match-head-commit", verdict.head_sha]
    if delete_branch:
        cmd.append("--delete-branch")
    proc = run(cmd)
    if proc.returncode != 0 and GRAPHQL_BLOCKED_MARKER in (proc.stderr + proc.stdout):
        logger.info("GraphQL blocked; arming %s#%s via the REST route.", repo, pr)
        proc = run(
            [
                "gh",
                "api",
                "-X",
                "PUT",
                f"repos/{repo}/pulls/{pr}/ccr/auto_merge",
                "-f",
                f"merge_method={strategy}",
            ]
        )
        if proc.returncode == 0:
            reported = _put_body_merge_method(proc.stdout)
            stored = reported if reported is not None else _stored_merge_method(repo, pr, run)
            if stored != strategy:
                detail = f"REST route stored merge method {stored or 'none'!r}, not the requested {strategy!r}"
                logger.warning("Not armed as requested on %s#%s: %s", repo, pr, detail)
                revoked, may_be_on = _revoke_rest_arm(repo, pr, run)
                full = f"{detail}; {revoked}"
                if may_be_on:
                    logger.error("DANGER %s#%s: %s", repo, pr, full)
                return ArmResult(False, verdict, full, auto_merge_may_be_on=may_be_on)
            moved = _rest_arm_head_moved(repo, pr, verdict, run)
            if moved is not None:
                return moved
        elif CLEAN_STATUS_MARKER in (proc.stderr + proc.stdout).lower():
            # Arm-only (#4249): never fall back to a direct merge or enqueue.
            detail = (
                "PR is already clean, so GitHub refused to arm auto-merge; arm-only policy "
                "never merges or enqueues directly (the merge queue or an owner must take it)"
            )
            logger.warning("Not armed on %s#%s: %s", repo, pr, detail)
            return ArmResult(False, verdict, detail)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        logger.warning("Could not arm auto-merge on %s#%s: %s", repo, pr, detail)
        return ArmResult(False, verdict, detail)

    logger.info("Auto-merge armed on %s#%s (%s).", repo, pr, strategy)
    return ArmResult(True, verdict, "armed")


def _rest_arm_head_moved(repo: str, pr: int, verdict: HoldVerdict, run: CommandRunner) -> ArmResult | None:
    """The REST arm route takes no head pin, so re-read the head and revoke on drift."""
    head = _current_head_sha(repo, pr, run)
    if head == verdict.head_sha:
        return None
    detail = f"head moved (evaluated {verdict.head_sha}, now {head or 'unknown'})"
    revoked, may_be_on = _revoke_rest_arm(repo, pr, run)
    full = f"{detail}; {revoked}"
    if may_be_on:
        logger.error("DANGER %s#%s: %s", repo, pr, full)
    else:
        logger.warning("Not armed on %s#%s: %s", repo, pr, full)
    return ArmResult(False, verdict, full, auto_merge_may_be_on=may_be_on)


def enqueue_stalled_pr(
    repo: str,
    pr: int,
    *,
    strategy: str = "squash",
    runner: CommandRunner | None = None,
) -> ArmResult:
    """Enqueue a green, already-armed PR that the merge queue never picked up.

    GitHub sometimes leaves a PR armed while its checks run, then never adds it
    to the merge queue once they pass (#2018). Re-arming is what unsticks it;
    this does the same thing directly with one ``enqueuePullRequest`` pinned to
    the verified head SHA.

    Preconditions: the caller has seen auto-merge armed and the PR clean.
    Postconditions: nothing is enqueued unless :func:`evaluate_hold` returned
    not-held AND the base branch has a merge queue AND the #4678 requeue
    suppression gate is silent on this unchanged head (#4784) AND, on the
    protected fleet mains, an independent exact-head PASS is recorded (#5064,
    matching :func:`arm_auto_merge`'s #4976 rule); a base without a queue is
    left alone (never merged directly); at most one GraphQL call is made.
    """
    run = runner or _default_runner
    verdict = disarm_if_held(repo, pr, runner=run)
    if verdict.held:
        logger.warning("Refusing to enqueue %s#%s: %s", repo, pr, verdict.describe())
        return ArmResult(False, verdict, "held")
    if not _base_has_merge_queue(repo, verdict.base_ref, run):
        return ArmResult(False, verdict, "base has no merge queue; left as is")
    suppressed = _requeue_suppression_refusal(repo, pr, verdict, run)
    if suppressed:
        logger.warning("Refusing to enqueue %s#%s: %s", repo, pr, suppressed)
        return ArmResult(False, verdict, suppressed)
    refusal = pass_gate_block_reason(repo, verdict)
    if refusal:
        logger.warning("Refusing to enqueue %s#%s: %s", repo, pr, refusal)
        return ArmResult(False, verdict, refusal)
    return _enqueue_clean_pr(repo, pr, strategy, verdict, run)


def _emit(message: str) -> None:
    """Write one CLI result line to stdout (the interface callers read)."""
    sys.stdout.write(f"{message}\n")


def _import_arm_cap_module() -> Any:
    """Load ``dispatch_arm_cap`` from ``backend/`` when present (RD-CI-005)."""
    backend = Path(__file__).resolve().parents[1] / "backend"
    if not backend.is_dir():
        return None
    path = str(backend)
    if path not in sys.path:
        sys.path.insert(0, path)
    try:
        import dispatch_arm_cap as arm_cap  # noqa: PLC0415
    except ImportError:
        return None
    return arm_cap


#: Set to 1/true/yes to make ``--arm`` require an independent PASS at the head.
REQUIRE_PASS_ENV = "AUTOMERGE_GUARD_REQUIRE_PASS"

#: Fleet repos whose ``main`` may never be armed without an independent exact-head
#: PASS, whoever the caller is (#4976: unreviewed merges and rejection bypasses on
#: the auto-arm paths). Slugs match case-insensitively with ``-`` as ``_``; the
#: short fleet forms are accepted because lanes cite repos by slug.
PASS_GATE_REPO_SLUGS = frozenset({"upstreamdrift", "ud", "runner_dashboard", "rd", "repository_management", "rm"})


def pass_gate_required(repo: str, base_ref: str) -> bool:
    """True when ``repo``'s ``base_ref`` is a protected fleet main needing a PASS.

    Pre: ``repo`` is ``owner/name`` (or a bare slug); ``base_ref`` may be empty.
    Post: only UpstreamDrift / Runner_Dashboard / Repository_Management targeting
    ``main`` gate; every other repo/base keeps the pre-#4976 opt-in semantics.
    """
    slug = str(repo).strip().split("/")[-1].casefold().replace("-", "_")
    return slug in PASS_GATE_REPO_SLUGS and str(base_ref).strip().casefold() == "main"


def pass_gate_block_reason(repo: str, verdict: HoldVerdict) -> str:
    """Why the #4976 PASS gate forbids arming this not-held verdict, or ``""``."""
    if not pass_gate_required(repo, verdict.base_ref):
        return ""
    return _pin_refusal(verdict, "", require_pass=True)


def pass_required(env: Mapping[str, str] | None = None) -> bool:
    """True when the environment asks every arm to require a PASS at the head."""
    source = os.environ if env is None else env
    return source.get(REQUIRE_PASS_ENV, "").strip().lower() in {"1", "true", "yes"}


def _current_head_sha(repo: str, pr: int, run: CommandRunner) -> str:
    proc = run(["gh", "api", f"repos/{repo}/pulls/{pr}", "--jq", ".head.sha"])
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _arm_cli(
    repo: str,
    pr: int,
    *,
    strategy: str,
    delete_branch: bool,
    arm_tier: str,
    dispatch_kind: str,
    repo_root: str,
    match_head_commit: str = "",
    require_pass: bool = False,
    runner: CommandRunner | None = None,
) -> int:
    """Run ``--arm`` with optional WIP-cap reservation (RD-CI-005)."""
    run = runner or _default_runner
    if match_head_commit:
        head = _current_head_sha(repo, pr, run)
        if not head or head != match_head_commit.strip():
            _emit(f"NOT armed {repo}#{pr}: head moved (expected {match_head_commit}, saw {head or 'unknown'})")
            return 1
    cap_token: str | None = None
    arm_cap = _import_arm_cap_module()
    if arm_cap is not None:
        root = Path(repo_root or ".").resolve()
        try:
            policy = arm_cap.load_policy(root)
            store_path = (
                arm_cap.resolve_store_path() if hasattr(arm_cap, "resolve_store_path") else arm_cap.DEFAULT_STORE_PATH
            )
            store = arm_cap.ArmCapStore(store_path)
            admit = arm_cap.admit_for_arm(
                repo,
                pr,
                arm_cap.AdmitContext(tier=arm_tier, dispatch_kind=dispatch_kind),  # type: ignore[arg-type]
                store=store,
                policy=policy,
            )
        except ValueError as exc:
            logger.warning("armed-PR cap policy unreadable; failing open: %s", exc)
            admit = None
        if admit is not None and not admit.allowed:
            _emit(f"NOT armed {repo}#{pr}: {admit.reason}")
            return EXIT_ARM_CAP_REFUSED
        if admit is not None and admit.reservation_token:
            cap_token = admit.reservation_token
            if admit.shadow_would_block:
                _emit(f"SHADOW would-block {repo}#{pr}: {admit.reason}")

    result = arm_auto_merge(
        repo,
        pr,
        strategy=strategy,
        delete_branch=delete_branch,
        match_head_commit=match_head_commit,
        require_pass=require_pass,
        **({"runner": runner} if runner else {}),
    )
    if arm_cap is not None and cap_token:
        store_path = (
            arm_cap.resolve_store_path() if hasattr(arm_cap, "resolve_store_path") else arm_cap.DEFAULT_STORE_PATH
        )
        cap_store = arm_cap.ArmCapStore(store_path)
        if result.armed or result.merged:
            cap_store.confirm_reservation(cap_token)
        else:
            cap_store.release_reservation(cap_token)
    if result.in_flight_hold_after_completion:
        _emit(f"IN-FLIGHT HOLD {repo}#{pr}: {result.reason()}")
        return EXIT_IN_FLIGHT_HOLD
    if result.pass_missing:
        _emit(f"SHADOW would-block {repo}#{pr}: no independent PASS recorded at head {result.verdict.head_sha}")
    if result.armed:
        _emit(f"armed {repo}#{pr}")
        return 0
    if result.merged:
        _emit(f"merged {repo}#{pr} ({strategy}; PR was already clean)")
        return 0
    if result.auto_merge_may_be_on:
        _emit(f"DANGER NOT armed {repo}#{pr}: {result.reason()}")
        return EXIT_ARM_MAY_BE_ON
    _emit(f"NOT armed {repo}#{pr}: {result.reason()}")
    return 1


def _disarm_cli(repo: str, pr: int, *, stale: bool, runner_kwargs: dict[str, Any]) -> int:
    """Run a disarm CLI flag and report the verdict as the exit code."""
    verdict = (disarm_if_stale_head if stale else disarm_if_held)(repo, pr, **runner_kwargs)
    _emit(f"{repo}#{pr}: {verdict.describe()}")
    return 1 if verdict.held else 0


def main(argv: Sequence[str] | None = None, *, runner: CommandRunner | None = None) -> int:
    """CLI: ``automerge_guard.py <owner/repo> <pr> [--arm] [--strategy squash]``.

    Without ``--arm`` this only reports. Exit code 0 means "safe to arm", 1
    means held (or, with ``--arm``, that arming did not happen), 2 means
    ``--require-app-token`` refused a non-App token (GOV-1, #1917), 3 means
    an unverified REST arm could not be revoked (auto-merge may still be ON), 4
    is the armed-PR cap refusal, and 5 means a hold appeared after merge or
    enqueue completed (#4315). On the protected fleet mains a not-held head
    without an independent exact-head PASS also reports 1: exit 0 there means
    the PASS gate is satisfied too (#4976).
    """
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", help="owner/name")
    parser.add_argument("pr", type=int)
    parser.add_argument("--arm", action="store_true", help="arm auto-merge if not held")
    parser.add_argument("--strategy", default="squash", choices=["squash", "merge", "rebase"])
    parser.add_argument("--delete-branch", action="store_true")
    parser.add_argument(
        "--require-app-token",
        action="store_true",
        help="exit 2 unless the active token is a GitHub App installation token",
    )
    parser.add_argument(
        "--arm-tier",
        default="agent",
        choices=["user", "repair", "agent"],
        help="dispatch tier for armed-PR cap bypass (RD-CI-005)",
    )
    parser.add_argument(
        "--dispatch-kind",
        default="",
        help="dispatch kind for repair-tier bypass (e.g. ci_fix:lint)",
    )
    parser.add_argument(
        "--repo-root",
        default="",
        help="repository root for config/dispatch_limits.json (default: cwd)",
    )
    parser.add_argument(
        "--match-head-commit",
        default="",
        help="refuse to arm unless the PR head SHA matches (merge shepherd pin)",
    )
    parser.add_argument(
        "--require-pass",
        action="store_true",
        help=f"refuse to arm without an independent PASS at the head (also {REQUIRE_PASS_ENV}=1)",
    )
    parser.add_argument(
        "--disarm-if-held",
        action="store_true",
        help="disarm an already-armed PR when a hold applies (author-bot safety path)",
    )
    parser.add_argument(
        "--disarm-if-stale-head",
        action="store_true",
        help="disarm an already-armed PR whose PASS is pinned to a previous head (#5126 synchronize hook)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    runner_kwargs = {"runner": runner} if runner else {}
    identity_ok = (
        check_token_identity(require_app_token=args.require_app_token, runner=runner)
        if runner
        else check_token_identity(require_app_token=args.require_app_token)
    )
    if not identity_ok:
        return EXIT_IDENTITY_REFUSED

    if args.arm:
        return _arm_cli(
            args.repo,
            args.pr,
            strategy=args.strategy,
            delete_branch=args.delete_branch,
            arm_tier=args.arm_tier,
            dispatch_kind=args.dispatch_kind,
            repo_root=args.repo_root,
            match_head_commit=args.match_head_commit,
            require_pass=args.require_pass or pass_required(),
            **runner_kwargs,
        )

    if args.disarm_if_stale_head or args.disarm_if_held:
        return _disarm_cli(args.repo, args.pr, stale=args.disarm_if_stale_head, runner_kwargs=runner_kwargs)
    verdict = evaluate_hold(args.repo, args.pr, **runner_kwargs)
    gate = "" if verdict.held else pass_gate_block_reason(args.repo, verdict)
    if gate:
        _emit(f"{args.repo}#{args.pr}: {gate}")
        return 1
    _emit(f"{args.repo}#{args.pr}: {verdict.describe()}")
    return 1 if verdict.held else 0


if __name__ == "__main__":
    raise SystemExit(main())
