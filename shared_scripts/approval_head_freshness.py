"""An approval only counts for the head it could actually have seen (RD #4251).

GitHub re-binds a pull-request review's ``commit_id`` to the PR's *current* head, so an
``APPROVED`` review filed before a commit existed still reads as an approval of it. Live
replay: UpstreamDrift #16967 — head ``073d1202`` was committed at ``2026-12-21T14:52:26Z``
by a merge of ``origin/main``, while review ``6441358907`` was submitted at
``2026-12-21T13:48:07Z`` and named the parent ``85b88e53`` in its body. Read against GitHub's
own bindings, that head carried one independent approval, so an arm would have merged a commit
no reviewer ever saw.

The rule has two parts:

1. An approval counts for the current head only when it was submitted at or after that
   commit's committer date.
2. An older approval still counts when the commit it judged is an ancestor of the head and the
   head's tree equals that commit's tree, so the advance commit added no content (Board RM#3258
   O1: ancestry plus empty diff).

Everything else refuses with :data:`REFUSAL_PREFIX`. Only git objects are read — commit SHA,
committer date, tree SHA, parents — never a commit message, so prose claiming "no functional
change" cannot clear the gate.

Why the author-written committer date is safe *here*: ``scripts.automerge_guard._head_arrival``
avoids it because a future-dated commit would postdate a reviewer's disarm and let automation
re-arm. This gate compares in the opposite direction — a future-dated head can only add a
refusal — so the stricter, author-controlled stamp is the right one to bind an approval to the
commit it judged.

No network and no ``gh``: callers supply the rows GitHub's ``/pulls/{pr}/commits`` route returns,
which :func:`commit_facts` parses.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from shared_scripts.independent_exact_head_review import head_sha_matches, parse_utc_stamp

#: Greppable reason code for a refusal raised by this module.
REFUSAL_CODE = "pre_head_approval"
#: Full prefix, matching the ``REFUSED <code>: <detail>`` convention already used by
#: ``backend/auto_arm_contract.hold_refusal_reason``.
REFUSAL_PREFIX = f"REFUSED {REFUSAL_CODE}:"

_TREE_DIFFERS = "head tree differs from reviewed tree"
_NO_PREDECESSOR = "no commit in the head's ancestry predates the approval"


@dataclass(frozen=True)
class CommitFact:
    """The git objects one pull-request commit row carries.

    Post: no commit message is retained, so no caller can decide from prose.
    """

    sha: str
    committed_at: str
    tree_sha: str
    parents: tuple[str, ...] = ()


def _text(value: object) -> str:
    """A stripped string for ``value``, or ``""`` when it is not one."""
    return value.strip() if isinstance(value, str) else ""


def _field(row: Mapping[str, Any], *path: str) -> str:
    """Walk ``path`` through nested mappings and return the final string value, or ``""``."""
    current: object = row
    for key in path:
        if not isinstance(current, Mapping):
            return ""
        current = current.get(key)
    return _text(current)


def commit_facts(rows: Sequence[Mapping[str, Any]]) -> dict[str, CommitFact]:
    """Index the git objects in ``/pulls/{pr}/commits`` rows by commit SHA.

    Pre: ``rows`` are REST commit objects.
    Post: keys are casefolded SHAs, and a row is kept only when it names its own SHA plus at
    least one git fact — a committer date or a tree — so a partial payload never registers an
    empty placeholder commit that could win a prefix lookup.
    """
    facts: dict[str, CommitFact] = {}
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        sha = _text(row.get("sha"))
        if not sha:
            continue
        key = sha.casefold()
        committed_at = _field(row, "commit", "committer", "date")
        tree_sha = _field(row, "commit", "tree", "sha")
        if not committed_at and not tree_sha:
            continue
        facts[key] = CommitFact(
            sha=key,
            committed_at=committed_at,
            tree_sha=tree_sha,
            parents=_parent_shas(row),
        )
    return facts


def _parent_shas(row: Mapping[str, Any]) -> tuple[str, ...]:
    """The parent SHAs a commit row names, ignoring a payload that carries no list."""
    raw = row.get("parents")
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(_text(parent.get("sha")) for parent in raw if isinstance(parent, Mapping) and _text(parent.get("sha")))


def _resolve(facts: Mapping[str, CommitFact], sha: str) -> str:
    """The fact key naming ``sha`` — exactly, or by unique prefix — else ``""``."""
    wanted = (sha or "").strip().casefold()
    if not wanted:
        return ""
    if wanted in facts:
        return wanted
    matches = [key for key in facts if head_sha_matches(wanted, key)]
    return matches[0] if len(matches) == 1 else ""


def head_commit_date(facts: Mapping[str, CommitFact], head_sha: str) -> str:
    """The committer date recorded for ``head_sha``, or ``""`` when the head is unknown."""
    key = _resolve(facts, head_sha)
    return facts[key].committed_at if key else ""


def ancestors_of(sha: str, facts: Mapping[str, CommitFact]) -> frozenset[str]:
    """Every known ancestor of ``sha``, walked out of the commit graph's parent links.

    Post: ancestors absent from ``facts`` (a mainline commit the PR's own list does not carry)
    are not guessed at, and ``sha`` is never listed as an ancestor of itself.
    """
    start = _resolve(facts, sha)
    if not start:
        return frozenset()
    seen: set[str] = set()
    queue = list(facts[start].parents)
    while queue:
        candidate = _resolve(facts, queue.pop())
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        queue.extend(facts[candidate].parents)
    seen.discard(start)
    return frozenset(seen)


def reviewed_commit_sha(
    facts: Mapping[str, CommitFact],
    head_sha: str,
    submitted_at: str,
) -> str:
    """The commit that was head when ``submitted_at`` was filed, recovered from the graph.

    Post: the newest ancestor of ``head_sha`` whose committer date is not after the approval, or
    ``""`` when the known ancestry holds none — including when either stamp will not parse.
    """
    approval = parse_utc_stamp(submitted_at)
    head = _resolve(facts, head_sha)
    if approval is None or not head:
        return ""
    best = ""
    best_stamp = None
    for key in ancestors_of(head, facts):
        stamped = parse_utc_stamp(facts[key].committed_at)
        if stamped is None or stamped > approval:
            continue
        if best_stamp is None or stamped > best_stamp:
            best, best_stamp = key, stamped
    return best


def content_free_advance(
    facts: Mapping[str, CommitFact],
    head_sha: str,
    reviewed_sha: str,
) -> bool:
    """Whether ``reviewed_sha`` is an ancestor of the head carrying an identical tree.

    Pre: both SHAs resolve inside ``facts``.
    Post: True only when the two trees are non-empty and equal, i.e. every commit between them
    added no content; an unreadable tree on either side yields False.
    """
    head = _resolve(facts, head_sha)
    reviewed = _resolve(facts, reviewed_sha)
    if not head or not reviewed or reviewed == head or reviewed not in ancestors_of(head, facts):
        return False
    head_tree = facts[head].tree_sha.casefold()
    reviewed_tree = facts[reviewed].tree_sha.casefold()
    return bool(head_tree and reviewed_tree and head_tree == reviewed_tree)


def pre_head_approval_reason(
    facts: Mapping[str, CommitFact],
    head_sha: str,
    submitted_at: str,
) -> str:
    """Why the approval behind ``submitted_at`` does not bind ``head_sha``, or ``""``.

    Pre: ``facts`` come from :func:`commit_facts` and ``submitted_at`` is that approval's own
    ``submitted_at`` / ``created_at`` stamp.
    Post: ``""`` when the approval postdates the head commit, when the advance commit added no
    content, or when the facts cannot answer at all — an unreadable head commit or an
    unparseable stamp proves no violation, the same treatment an unreadable commit history gets
    in ``scripts/automerge_guard._independent_review_state``. Otherwise a :data:`REFUSAL_PREFIX`
    reason naming both stamps and the tree comparison.
    """
    head = _resolve(facts, head_sha)
    head_stamp = parse_utc_stamp(facts[head].committed_at) if head else None
    approval = parse_utc_stamp(submitted_at)
    if not head or head_stamp is None or approval is None:
        return ""
    if approval >= head_stamp:
        return ""
    reviewed = reviewed_commit_sha(facts, head, submitted_at)
    if reviewed and content_free_advance(facts, head, reviewed):
        return ""
    detail = _TREE_DIFFERS if reviewed else _NO_PREDECESSOR
    recorded_at = facts[head].committed_at
    return f"{REFUSAL_PREFIX} approval submitted {submitted_at.strip()} predates head commit {recorded_at} and {detail}"
