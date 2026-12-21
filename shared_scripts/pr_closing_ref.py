"""Validate one GitHub issue closing reference before PR handoff.

Vendored from Repository_Management (validator ref 385c85bc): this public repo cannot call
RM's internal reusable workflow. Report-only: policy verdicts always exit 0, emitting
``::warning::``. Divergence from the RM copy (#5203, RD-only): the ``main`` emission layer
logs a payload-free summary — ``check=closing_ref pr=<n> outcome=<pass|warning> code=<token>``
— instead of the human message, because the message can quote body-derived text. Every
``ValidationResult`` therefore carries a fixed ``code``; an unknown situation is reported
as ``outcome=error`` and exits 2, never as a default. Validation rules are unchanged.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

CLOSING_REF = re.compile(
    r"(?im)^\s*(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+"
    r"(?:(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+))?#(?P<number>\d+)\s*$"
)
CLOSING_KEYWORD = re.compile(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\b", re.I)
ALLOWED_CROSS_REPO = {"D-sorganization/Tools_Private": "D-sorganization/Tools"}
BOT_AUTHORS = {"dependabot[bot]", "github-actions[bot]"}

# One fixed code per situation (#5203). The emission layer only ever logs these
# tokens plus numeric ids, so contributor-derived message text never reaches logs.
VALIDATION_CODES = frozenset(
    {
        "bot_no_issue_exempt",
        "single_closing_ref_required",
        "self_target",
        "cross_repo_not_allowed",
        "lookup_failed",
        "target_missing",
        "target_is_pull",
        "target_not_open",
        "target_open",
        "github_closing_ref_unrecognized",
        "github_verification_failed",
    }
)


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    message: str
    retry: bool = False
    code: str = ""


Lookup = Callable[[str, int], dict[str, str] | None]


def _json_object(raw: str) -> dict[str, object] | None:
    """Parse a JSON object, or ``None`` when ``raw`` is empty."""
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("gh api returned malformed JSON") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("gh api returned a non-object payload")
    return parsed


def _status_code(payload: dict[str, object] | None) -> int | None:
    """Return an HTTP status embedded in a GitHub error object."""
    if payload is None:
        return None
    status = payload.get("status")
    if isinstance(status, int):
        return status
    if isinstance(status, str) and status.isdecimal():
        return int(status)
    return None


def _gh_api_json(args: Sequence[str]) -> dict[str, object] | None:
    """Return one ``gh api`` JSON object, ``None`` on HTTP 404; any other failure raises RuntimeError."""
    result = subprocess.run(
        ["gh", "api", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    stdout = result.stdout or ""
    stderr = result.stderr or ""
    try:
        payload = _json_object(stdout)
    except RuntimeError:
        if result.returncode != 0 and "HTTP 404" in stderr:
            return None
        raise
    if result.returncode == 0:
        if payload is None:
            raise RuntimeError("gh api returned no JSON object")
        return payload
    if _status_code(payload) == 404 or "HTTP 404" in stderr:
        return None
    detail = (stderr or stdout or "gh api failed").strip()
    raise RuntimeError(detail)


def _lookup_github(repo: str, number: int) -> dict[str, str] | None:
    """Return ``{"kind": "issue", "state"}``, ``{"kind": "pull"}``, or ``None`` when the number does not exist.

    The REST issues endpoint serves both issues and pull requests; transport and permission failures raise.
    """
    if number < 1 or repo.count("/") != 1:
        raise ValueError("repo must be Owner/Repo and number must be positive")
    owner, name = repo.split("/", maxsplit=1)
    payload = _gh_api_json([f"repos/{owner}/{name}/issues/{number}"])
    if payload is None:
        return None
    if "pull_request" in payload:
        return {"kind": "pull"}
    state = payload.get("state")
    if not isinstance(state, str) or not state:
        raise RuntimeError("GitHub issue payload is missing state")
    return {"kind": "issue", "state": state.upper()}


def validate_closing_reference(
    body: str,
    *,
    repo: str,
    pr_number: int,
    labels: Sequence[str],
    lookup: Lookup = _lookup_github,
    author: str = "",
) -> ValidationResult:
    """Require exactly one valid, open issue reference; API errors stay neutral."""
    if not repo or "/" not in repo or pr_number < 1:
        raise ValueError("repo must be Owner/Repo and pr_number must be positive")
    if "no-issue" in labels and author in BOT_AUTHORS:
        return ValidationResult(True, "Exempt bot PR labeled no-issue.", code="bot_no_issue_exempt")
    refs = list(CLOSING_REF.finditer(body))
    if len(refs) != 1 or len(CLOSING_KEYWORD.findall(body)) != 1:
        return ValidationResult(
            False, "PR body must contain exactly one closing reference.", code="single_closing_ref_required"
        )
    match = refs[0]
    target_repo = f"{match.group('owner')}/{match.group('repo')}" if match.group("owner") else repo
    number = int(match.group("number"))
    if target_repo == repo and number == pr_number:
        return ValidationResult(False, "Closing reference targets this PR's own number.", code="self_target")
    if target_repo != repo and ALLOWED_CROSS_REPO.get(repo) != target_repo:
        return ValidationResult(
            False,
            f"Cross-repo closing reference to {target_repo} is not allowed.",
            code="cross_repo_not_allowed",
        )
    try:
        target = lookup(target_repo, number)
    except Exception:
        return ValidationResult(False, "GitHub lookup failed; retry validation.", retry=True, code="lookup_failed")
    if target is None:
        return ValidationResult(False, f"Target #{number} does not exist.", code="target_missing")
    if target.get("kind") != "issue":
        return ValidationResult(False, f"Target #{number} is a pull request, not an issue.", code="target_is_pull")
    if target.get("state") != "OPEN":
        return ValidationResult(False, f"Target issue #{number} is not open.", code="target_not_open")
    return ValidationResult(True, f"Closing reference targets open issue #{number}.", code="target_open")


def _emit(line: str) -> None:
    """Write one workflow-command / log line to stdout."""
    sys.stdout.write(line + "\n")


def main() -> int:
    """Validate pull request metadata passed as JSON-safe environment values."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    body_json = os.environ.get("PR_BODY_JSON", "")
    labels_json = os.environ.get("PR_LABELS_JSON", "")
    number_value = os.environ.get("PR_NUMBER", "")
    if not body_json or not labels_json or not number_value:
        raise ValueError("PR_BODY_JSON, PR_LABELS_JSON, and PR_NUMBER are required")
    try:
        body = json.loads(body_json)
        labels = json.loads(labels_json)
        pr_number = int(number_value)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("pull request metadata is malformed") from exc
    if not isinstance(body, str) or not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
        raise ValueError("pull request body and labels have invalid types")
    result = validate_closing_reference(
        body,
        repo=repo,
        pr_number=pr_number,
        labels=labels,
        author=os.environ.get("PR_AUTHOR", ""),
    )
    if result.valid and result.code == "target_open":
        owner, name = repo.split("/", maxsplit=1)
        query = (
            "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){"
            "pullRequest(number:$number){closingIssuesReferences(first:20){nodes{number repository{nameWithOwner}}}}}}"
        )
        try:
            cmd = ["gh", "api", "graphql", "-f", f"query={query}", "-F", f"owner={owner}", "-F", f"repo={name}"]
            response = subprocess.run([*cmd, "-F", f"number={pr_number}"], check=True, capture_output=True, text=True)
            closes = json.loads(response.stdout)["data"]["repository"]["pullRequest"]
            expected = list(CLOSING_REF.finditer(body))[0]
            expected_repo = f"{expected.group('owner')}/{expected.group('repo')}" if expected.group("owner") else repo
            references = closes["closingIssuesReferences"]["nodes"]
            if expected_repo == repo and not any(
                item["number"] == int(expected.group("number")) and item["repository"]["nameWithOwner"] == repo
                for item in references
            ):
                result = ValidationResult(
                    False,
                    "GitHub does not recognize the same-repo closing reference; check syntax.",
                    code="github_closing_ref_unrecognized",
                )
        except Exception:
            result = ValidationResult(
                False,
                "GitHub closing-reference verification failed; retry validation.",
                retry=True,
                code="github_verification_failed",
            )
    if result.code not in VALIDATION_CODES:
        # Design by Contract: an unknown situation is an error, never a default.
        _emit(f"::error::check=closing_ref pr={pr_number} outcome=error code=unmapped_verdict")
        return 2
    outcome = "pass" if result.valid else "warning"
    line = f"check=closing_ref pr={pr_number} outcome={outcome} code={result.code}"
    _emit(line)
    if result.retry or not result.valid:
        _emit("::warning::" + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
