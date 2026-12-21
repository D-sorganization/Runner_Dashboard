"""Validate one GitHub issue closing reference before PR handoff.

Vendored from Repository_Management (validator ref 385c85bc): this public repo cannot call
RM's internal reusable workflow. Report-only: policy verdicts always exit 0, emitting
``::warning::``. Divergence from the RM copy (#5203, RD-only): the ``main`` emission layer
logs a payload-free summary — ``check=closing_ref pr=<n> outcome=<pass|warning|error> code=<token>``
— instead of the human message, because the message can quote body-derived text. Every
``ValidationResult`` therefore carries a fixed ``code``; an unknown situation is reported
as ``outcome=error`` and exits 2, never as a default. A lookup or verification failure is
tooling unavailable, and a malformed envelope is a contract failure: both emit the same
typed ``outcome=error`` state (never a policy ``warning``) with a fixed code and only the
PR number as identifier. PR metadata comes either from the explicit JSON env values or,
in the workflow, from the runner's own ``GITHUB_EVENT_PATH`` payload; either way the
number and repository are bound once, in one validated envelope, and every consumer
reads them from it. ``CONTRACT_VERSION`` is the capability the workflow's trusted-base
checkout probe compares before running this module at all. Validation rules are
unchanged.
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

# The capability the workflow's trusted-base probe compares: the base checkout must
# declare this exact version, or the step skips (unversioned) or errors (mismatch).
# The probe imports this module and reads the attribute, so a base that cannot be
# imported is a distinct error, never an "unversioned" skip.
# Bump it whenever the emission/input contract below changes incompatibly.
CONTRACT_VERSION = 1
CONTRACT_VERSION_FLAG = "--contract-version"

# Bounded so a hung `gh` call cannot block the caller; utf-8 so a non-ASCII payload
# is decoded the same regardless of the runner's locale.
GITHUB_TIMEOUT_SECONDS = 30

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

# Validation codes that describe unavailable or broken tooling, not a policy
# verdict: they are emitted as ``outcome=error`` (exit 2), never as a warning.
ERROR_CODES = frozenset({"lookup_failed", "github_verification_failed"})


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    message: str
    retry: bool = False
    code: str = ""


@dataclass(frozen=True)
class Envelope:
    """One validated source of PR metadata, read identically by every consumer."""

    repo: str
    number: int
    body: str
    labels: tuple[str, ...]
    author: str


class EnvelopeError(ValueError):
    """A malformed or self-inconsistent event envelope, carrying a fixed emission code."""

    def __init__(self, code: str, ident: str = "", file: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.ident = ident
        self.file = file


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
        encoding="utf-8",
        timeout=GITHUB_TIMEOUT_SECONDS,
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


def _emit_error(pr_ident: str, code: str, file: str = "") -> int:
    """Emit one typed ERROR state: fixed code plus the PR number, never payload text."""
    suffix = f" file={file}" if file else ""
    _emit(f"::error::check=closing_ref pr={pr_ident} outcome=error code={code}{suffix}")
    return 2


_SAFE_FILE_IDENT = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _file_ident(path: str) -> str:
    """The basename of a local file, safe to log: never its directory."""
    name = os.path.basename(path)
    return name if _SAFE_FILE_IDENT.fullmatch(name) else "redacted"


def _env_pr_ident() -> str:
    """The stable identifier usable when the envelope cannot be parsed."""
    value = os.environ.get("PR_NUMBER", "")
    return value if value.isdecimal() and int(value) > 0 else "unknown"


def _positive_int(value: object, ident: str = "") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EnvelopeError("malformed_envelope", ident)
    return value


def _repo_name(value: object, ident: str = "") -> str:
    """Validate one ``Owner/Repo`` string."""
    if not isinstance(value, str):
        raise EnvelopeError("malformed_envelope", ident)
    owner, _, name = value.partition("/")
    if not owner or not name or "/" in name:
        raise EnvelopeError("malformed_envelope", ident)
    return value


def _sub_mapping(container: dict[str, object], key: str, ident: str) -> dict[str, object] | None:
    value = container.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise EnvelopeError("malformed_envelope", ident)
    return value


def _bound_repo(candidates: Sequence[tuple[str, object]], ident: str) -> str:
    """Require every present repository source to name the same ``Owner/Repo``.

    The repository is bound once, from the same envelope as the PR number, instead
    of each call site reading its own source (env or payload). Sources that
    disagree are a contract failure, never silently resolved by precedence.
    """
    names = {_source: _repo_name(value, ident) for _source, value in candidates if value is not None}
    if not names:
        raise EnvelopeError("malformed_envelope", ident)
    if len(set(names.values())) != 1:
        raise EnvelopeError("envelope_mismatch", ident)
    return next(iter(names.values()))


def _event_payload() -> dict[str, object]:
    """Load the runner's event payload file as one object."""
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not event_path:
        raise EnvelopeError("malformed_envelope", _env_pr_ident())
    try:
        with open(event_path, encoding="utf-8") as handle:
            event = json.load(handle)
    except UnicodeDecodeError:
        # A decode failure is a contract error, not a crash: the escaping
        # traceback would print the full local path, so only the basename is named.
        raise EnvelopeError("malformed_envelope", _env_pr_ident(), file=_file_ident(event_path)) from None
    except (OSError, json.JSONDecodeError) as exc:
        raise EnvelopeError("malformed_envelope", _env_pr_ident()) from exc
    if not isinstance(event, dict):
        raise EnvelopeError("malformed_envelope", _env_pr_ident())
    return event


def _envelope_from_event(event: dict[str, object]) -> Envelope:
    """Validate the ``pull_request`` payload against the env values the workflow also sets."""
    pull_request = event.get("pull_request")
    if not isinstance(pull_request, dict):
        raise EnvelopeError("malformed_envelope", _env_pr_ident())
    number = _positive_int(pull_request.get("number"))
    ident = str(number)
    env_number = os.environ.get("PR_NUMBER", "")
    if env_number and (not env_number.isdecimal() or int(env_number) != number):
        # A number from one source and a payload from another is exactly the
        # mismatch that made the old precedence order silently wrong.
        raise EnvelopeError("envelope_mismatch", ident)
    repository = _sub_mapping(event, "repository", ident)
    base = _sub_mapping(pull_request, "base", ident)
    base_repo = _sub_mapping(base, "repo", ident) if base is not None else None
    repo = _bound_repo(
        (
            ("event.repository.full_name", repository.get("full_name") if repository is not None else None),
            ("pull_request.base.repo.full_name", base_repo.get("full_name") if base_repo is not None else None),
            ("GITHUB_REPOSITORY", os.environ.get("GITHUB_REPOSITORY") or None),
        ),
        ident,
    )
    body = pull_request.get("body")
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise EnvelopeError("malformed_envelope", ident)
    labels_value = pull_request.get("labels")
    if labels_value is None:
        labels_value = []
    if not isinstance(labels_value, list):
        raise EnvelopeError("malformed_envelope", ident)
    labels: list[str] = []
    for label in labels_value:
        name = label.get("name") if isinstance(label, dict) else None
        if not isinstance(name, str):
            raise EnvelopeError("malformed_envelope", ident)
        labels.append(name)
    user = pull_request.get("user")
    author = user.get("login") if isinstance(user, dict) else None
    if not isinstance(author, str):
        raise EnvelopeError("malformed_envelope", ident)
    return Envelope(repo=repo, number=number, body=body, labels=tuple(labels), author=author)


def _envelope_from_env(body_json: str) -> Envelope:
    """Validate the explicit JSON env values used by local callers and tests."""
    labels_json = os.environ.get("PR_LABELS_JSON", "")
    number_value = os.environ.get("PR_NUMBER", "")
    repo_value = os.environ.get("GITHUB_REPOSITORY", "")
    if not labels_json or not number_value.isdecimal() or not repo_value:
        raise EnvelopeError("malformed_envelope", _env_pr_ident())
    number = _positive_int(int(number_value), _env_pr_ident())
    ident = str(number)
    try:
        body = json.loads(body_json)
        labels = json.loads(labels_json)
    except json.JSONDecodeError as exc:
        raise EnvelopeError("malformed_envelope", ident) from exc
    if not isinstance(body, str) or not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
        raise EnvelopeError("malformed_envelope", ident)
    return Envelope(
        repo=_repo_name(repo_value, ident),
        number=number,
        body=body,
        labels=tuple(labels),
        author=os.environ.get("PR_AUTHOR", ""),
    )


def _envelope() -> Envelope:
    """Resolve PR metadata from exactly one contract source: payload or explicit env.

    Two contract sources, never a mix: the explicit ``PR_BODY_JSON`` /
    ``PR_LABELS_JSON`` / ``PR_NUMBER`` values keep local and test callers
    working, while the workflow reads the payload the runner already has so no
    contributor text ever becomes a logged ``env:`` value.
    """
    body_json = os.environ.get("PR_BODY_JSON")
    if body_json is not None:
        return _envelope_from_env(body_json)
    return _envelope_from_event(_event_payload())


def _verify_github_closing_ref(result: ValidationResult, *, body: str, repo: str, pr_number: int) -> ValidationResult:
    """Cross-check a same-repo closing reference against GitHub's own parse.

    Transport, permission and payload-shape failures all become the typed
    ``github_verification_failed`` result (emitted as ``outcome=error``), never
    a policy warning and never an exception out of ``main``.
    """
    owner, name = repo.split("/", maxsplit=1)
    query = (
        "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){"
        "pullRequest(number:$number){closingIssuesReferences(first:20){nodes{number repository{nameWithOwner}}}}}}"
    )
    try:
        cmd = ["gh", "api", "graphql", "-f", f"query={query}", "-F", f"owner={owner}", "-F", f"repo={name}"]
        response = subprocess.run(
            [*cmd, "-F", f"number={pr_number}"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=GITHUB_TIMEOUT_SECONDS,
        )
        closes = json.loads(response.stdout)["data"]["repository"]["pullRequest"]
        expected = list(CLOSING_REF.finditer(body))[0]
        expected_repo = f"{expected.group('owner')}/{expected.group('repo')}" if expected.group("owner") else repo
        references = closes["closingIssuesReferences"]["nodes"]
        if expected_repo == repo and not any(
            item["number"] == int(expected.group("number")) and item["repository"]["nameWithOwner"] == repo
            for item in references
        ):
            return ValidationResult(
                False,
                "GitHub does not recognize the same-repo closing reference; check syntax.",
                code="github_closing_ref_unrecognized",
            )
    except Exception:
        return ValidationResult(
            False,
            "GitHub closing-reference verification failed; retry validation.",
            retry=True,
            code="github_verification_failed",
        )
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """Validate pull request metadata: JSON-safe env values or the event payload.

    ``argv`` defaults to no arguments (not ``sys.argv``) so library/test callers
    keep the old no-argument behaviour; the CLI entry point passes ``sys.argv[1:]``.
    """
    args = list(argv or ())
    if args == [CONTRACT_VERSION_FLAG]:
        _emit(str(CONTRACT_VERSION))
        return 0
    if args:
        return _emit_error(_env_pr_ident(), "unexpected_arguments")
    try:
        envelope = _envelope()
    except EnvelopeError as exc:
        return _emit_error(exc.ident or _env_pr_ident(), exc.code, exc.file)
    try:
        result = validate_closing_reference(
            envelope.body,
            repo=envelope.repo,
            pr_number=envelope.number,
            labels=envelope.labels,
            author=envelope.author,
        )
    except ValueError:
        return _emit_error(str(envelope.number), "malformed_envelope")
    if result.valid and result.code == "target_open":
        result = _verify_github_closing_ref(
            result,
            body=envelope.body,
            repo=envelope.repo,
            pr_number=envelope.number,
        )
    if result.code not in VALIDATION_CODES:
        # Design by Contract: an unknown situation is an error, never a default.
        return _emit_error(str(envelope.number), "unmapped_verdict")
    if result.code in ERROR_CODES:
        return _emit_error(str(envelope.number), result.code)
    outcome = "pass" if result.valid else "warning"
    line = f"check=closing_ref pr={envelope.number} outcome={outcome} code={result.code}"
    _emit(line)
    if result.retry or not result.valid:
        _emit("::warning::" + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
