"""Issue and hold-label ports for the ejection responder (#4920).

The GitHub adapters take a command runner so tests never shell out.
The ledger-backed issue port is the default sink: it allocates a number
and posts nothing to GitHub. Set ``EJECTION_ISSUE_SINK=gh`` to open issues.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from coordination.ejection_responder import (
    HOLD_LABELS,
    REQUESTER,
    ContractError,
    EjectionResponder,
    ResponderConfig,
    config_from_env,
)
from coordination.ejection_store import EjectionLedger

GhRun = Callable[[Sequence[str]], str]
_ISSUE_NUMBER = re.compile(r"/issues/(\d+)")


def default_gh_run(argv: Sequence[str]) -> str:
    """Run ``gh`` and return stdout. Raises ``ContractError`` when gh fails."""
    completed = subprocess.run(
        ["gh", *argv],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or "gh command failed"
        raise ContractError(detail)
    return completed.stdout


def _parse_created_issue(text: str) -> int:
    match = _ISSUE_NUMBER.search(text)
    if match is None:
        raise ContractError("issue create did not return an issue number")
    return int(match.group(1))


def _parse_listed_issue(text: str) -> int | None:
    data = json.loads(text or "[]")
    if not data:
        return None
    return int(data[0]["number"])


class GhCommandIssuePort:
    """Open or update one GitHub issue. ``existing`` wins over a second create."""

    def __init__(self, run: GhRun) -> None:
        self._run = run

    def open_or_update(
        self,
        *,
        repo: str,
        signature: str,
        title: str,
        body: str,
        existing: int | None,
    ) -> int:
        full = f"D-sorganization/{repo}"
        if existing is not None:
            self._run(["issue", "comment", str(existing), "--repo", full, "--body", body])
            return existing
        listed = self._run(
            [
                "issue",
                "list",
                "--repo",
                full,
                "--search",
                f"ejection-signature:{signature} in:body",
                "--state",
                "open",
                "--json",
                "number",
            ]
        )
        found = _parse_listed_issue(listed)
        if found is not None:
            self._run(["issue", "comment", str(found), "--repo", full, "--body", body])
            return found
        created = self._run(["issue", "create", "--repo", full, "--title", title, "--body", body])
        return _parse_created_issue(created)

    def post_audit_comment(self, *, repo: str, issue: int, comment: str) -> None:
        self._run(["issue", "comment", str(issue), "--repo", f"D-sorganization/{repo}", "--body", comment])


class GhHoldLabelPort:
    """Apply a hold label only when the caller presents an owner record.

    Preconditions: ``owner_record`` is non-blank and ``label`` is a hold label.
    Postcondition: ``gh issue edit --add-label`` ran once, or ``ContractError``
    and the runner was not called.
    """

    def __init__(self, run: GhRun) -> None:
        self._run = run

    def apply(self, *, repo: str, issue: int, label: str, owner_record: str) -> None:
        if label.casefold() not in HOLD_LABELS:
            raise ContractError(f"{label} is not a hold label")
        if not owner_record or not owner_record.strip():
            raise ContractError("owner record required")
        self._run(
            [
                "issue",
                "edit",
                str(issue),
                "--repo",
                f"D-sorganization/{repo}",
                "--add-label",
                label,
            ]
        )


class LedgerIssuePort:
    """Allocate issue numbers from the ledger. Does not call GitHub."""

    def __init__(self, ledger: EjectionLedger) -> None:
        self._ledger = ledger

    def open_or_update(
        self,
        *,
        repo: str,
        signature: str,
        title: str,
        body: str,
        existing: int | None,
    ) -> int:
        del repo, signature, title, body
        if existing is not None:
            return existing
        return self._ledger.allocate_issue_number()

    def post_audit_comment(self, *, repo: str, issue: int, comment: str) -> None:
        del repo, issue, comment


class BoundedDispatchPort:
    """Return one lane id. The ledger is what makes the dispatch durable."""

    def dispatch_fix_lane(self, **kwargs: object) -> str:
        provider = str(kwargs.get("provider", "cursor"))
        issue = kwargs.get("issue", 0)
        signature = str(kwargs.get("signature", ""))[:16]
        return f"ejection-{provider}-{issue}-{signature}"


class NoHoldPort:
    def owner_record(self, *, repo: str, label: str) -> str | None:
        del repo, label
        return None


class NoLabelPort:
    def apply(self, *, repo: str, issue: int, label: str, owner_record: str) -> None:
        del repo, issue, label, owner_record


class LedgerReviewPort:
    """Record an independent-review route. This port does not approve or merge."""

    def __init__(self, ledger: EjectionLedger, clock: Callable[[], float]) -> None:
        self._ledger = ledger
        self._clock = clock

    def enqueue_exact_head(self, *, repo: str, pr: int, head_oid: str, requester: str) -> None:
        if requester != REQUESTER:
            raise ContractError("review requester must be the ejection responder")
        created = datetime.fromtimestamp(self._clock(), UTC).isoformat()
        self._ledger.record_review(repo, pr, head_oid, requester, created)


def build_responder(
    env: Mapping[str, str] | None = None,
    *,
    clock: Callable[[], float] | None = None,
) -> EjectionResponder:
    """Compose a responder from the environment. The untouched product repo is still refused."""
    import os
    import time

    source = os.environ if env is None else env
    root = Path(source.get("DASHBOARD_STATE_DIR", "state"))
    host = source.get("RESPONDER_HOST", "nodea")
    cap = int(source.get("RESPONDER_HOST_CAP", "4"))
    provider = source.get("RESPONDER_PROVIDER", "cursor")
    process_id = source.get("RESPONDER_PROCESS_ID", f"ejection-{os.getpid()}")
    config: ResponderConfig = config_from_env(
        source,
        process_id=process_id,
        host=host,
        host_cap=cap,
        provider=provider,
    )
    ledger = EjectionLedger(
        root / "ejection.sqlite3",
        root / "ejection_idempotency.sqlite3",
        root / "ejection_leases.sqlite3",
    )
    tick = clock or time.time
    issues: GhCommandIssuePort | LedgerIssuePort
    if source.get("EJECTION_ISSUE_SINK", "").strip().lower() == "gh":
        issues = GhCommandIssuePort(default_gh_run)
    else:
        issues = LedgerIssuePort(ledger)
    return EjectionResponder(
        ledger=ledger,
        issues=issues,
        dispatch=BoundedDispatchPort(),
        review=LedgerReviewPort(ledger, tick),
        labels=NoLabelPort(),
        holds=NoHoldPort(),
        config=config,
        clock=tick,
    )
