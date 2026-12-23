"""Deterministic CI failure bucketing in shadow mode (#5304, panel th_c99b2384fa10 PR 1).

Pure and side-effect free: the same ``(workflow_name, log_excerpt, failing_tests,
conclusion)`` always yields the same bucket and signature. Shadow contract: the
result is recorded next to the legacy ``classify_failure_type`` outcome for
comparison and is never consulted for eligibility or routing in this pilot;
promotion to a kill-switched canary is PR 2 (#5305), gated on 50+ clean shadow
samples in the CI-fix audit log.

Precedence (first match wins): specific log/conclusion cues beat the generic
workflow name, so a merge conflict logged on a lint workflow still buckets as a
conflict. Buckets reuse the legacy names (``lint``/``conflict``/``security``/
``spec``/``test``) where they mean the same thing and add finer ones
(``timeout``/``cancelled``/``runner``/``type``/``build``/``unknown``).
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import asdict, dataclass
from typing import Any

from ci_fix_dispatch import classify_failure_type

MODE_ENV = "CI_FAILURE_BUCKETING_MODE"
LEGACY_BUCKETS = frozenset({"lint", "conflict", "security", "spec", "test"})

# A bare "no such file or directory" is deliberately absent: tests raise it too.
_RUNNER_CUES = (
    "runner lost communication",
    "no space left on device",
    "disk full",
    "command not found",  # vanished toolchain binary on the runner (#1945)
    "network is unreachable",
    "could not resolve host",
    "connection reset by peer",
    "the runner has received a shutdown",
    "runner received a shutdown",
)
# No bare "timeout": it matches test file names and ``pytest --timeout=60``.
_TIMEOUT_CUES = (
    "timed out",
    "timeout ><n>",
    "timeout (><n",  # pytest-timeout: "Failed: Timeout (>1.0s)"
    "due to timeout",
    "+++ timeout",
    "timeouterror",
    "timeout exceeded",
    "deadline exceeded",
)
_CONFLICT_CUES = ("merge conflict", "conflict (", "automatic merge failed", "has conflicts")
_SECURITY_CUES = ("codeql", "secret scanning", "security vulnerability", "dependabot alert")
_LINT_WORKFLOW_CUES = ("lint", "ruff", "format", "style", "black")
_TYPE_CUES = ("mypy", "incompatible types", "type error", "tsc ", "error ts", "typecheck")
_BUILD_CUES = ("npm err!", "command failed with exit code", "build failed", "compile error", "compilation failed")
_SPEC_WORKFLOW_CUES = ("spec", "contract")
_TEST_WORKFLOW_CUES = ("test", "pytest", "unittest", "vitest", "jest")

# Output of a test run: the runner's name, or a raised ``FooError:`` / ``FooException:``.
_TEST_LOG_RE = re.compile(r"\b(?:pytest|vitest|jest)\b|[a-z](?:error|exception):")
# Lines worth hashing when no test names are known (setup chatter is not).
_ERROR_LINE_RE = re.compile(
    r"(?:error|exception)\b|\berr!|\bfailed\b|conflict|timed out|not found|lost communication|no space"
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_HEX_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_TIMESTAMP_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}([t ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(z|[+-]\d{2}:?\d{2})?)?\b")
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_ABS_PATH_RE = re.compile(r"(?:[a-z]:)?(?:/[\w.\-]+)+(?:/[\w.\-]+)*", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class FailureBucket:
    """One shadow bucketing decision. ``mode`` is always ``shadow`` when present."""

    bucket: str
    signature: str
    legacy_failure_type: str
    agrees_with_legacy: bool
    mode: str = "shadow"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_bucketing_mode(environ: dict[str, str] | None = None) -> str:
    """Pilot PR 1 mode: ``off`` disables; anything else (incl. unset/garbage) is ``shadow``.

    Pre: ``environ`` values are strings. Post: result is ``off`` or ``shadow`` —
    never a canary/enforcing mode, which PR 2 (#5305) owns.
    """
    env = os.environ if environ is None else environ
    return "off" if str(env.get(MODE_ENV, "")).strip().lower() == "off" else "shadow"


def _normalize(text: str) -> str:
    """Strip volatile detail so equivalent failures share a signature."""
    text = _ANSI_RE.sub("", text.lower())
    text = _TIMESTAMP_RE.sub("<ts>", text)
    text = _ABS_PATH_RE.sub("<path>", text)
    text = _HEX_RE.sub("<sha>", text)
    return _NUMBER_RE.sub("<n>", text)


def _signature(bucket: str, workflow_name: str, failing_tests: list[str], log_excerpt: str) -> str:
    detail = ",".join(sorted(set(failing_tests)))
    if not detail:
        cues = [line.strip() for line in _normalize(log_excerpt).splitlines() if line.strip()]
        first_error = next((line for line in cues if _ERROR_LINE_RE.search(line)), cues[0] if cues else bucket)
        detail = first_error[:120]
    return hashlib.sha256(f"{bucket}|{workflow_name.strip().lower()}|{detail}".encode()).hexdigest()[:16]


def _classify(bucket_hint: str, wf: str, log: str, tests: list[str], conclusion: str) -> str:
    if conclusion == "cancelled":
        return "cancelled"
    if any(cue in log for cue in _RUNNER_CUES):
        return "runner"
    if any(cue in log for cue in _TIMEOUT_CUES) or "timed_out" in wf:
        return "timeout"
    if any(cue in log for cue in _CONFLICT_CUES):
        return "conflict"
    if any(cue in log for cue in _SECURITY_CUES) or any(cue in wf for cue in ("security", "audit", "secret")):
        return "security"
    if any(cue in wf for cue in _LINT_WORKFLOW_CUES) or "f401" in log:
        return "lint"
    if any(cue in log for cue in _TYPE_CUES) or "type" in wf and "typecheck" in wf:
        return "type"
    if any(cue in log for cue in _BUILD_CUES):
        return "build"
    if any(cue in wf for cue in _SPEC_WORKFLOW_CUES):
        return "spec"
    if tests or any(cue in wf for cue in _TEST_WORKFLOW_CUES) or "failed" in log or _TEST_LOG_RE.search(log):
        return "test"
    return bucket_hint if bucket_hint in LEGACY_BUCKETS and ("failed" in log or tests) else "unknown"


def bucket_ci_failure(
    *,
    workflow_name: str | None,
    log_excerpt: str | None,
    failing_tests: list[str] | None,
    conclusion: str | None = None,
    mode: str | None = None,
) -> FailureBucket | None:
    """Bucket one CI failure deterministically, or ``None`` when bucketing is off.

    Pre: inputs may be ``None`` (coerced to empty). Post (when not ``None``):
    ``bucket``/``signature`` depend only on the normalized inputs, and
    ``legacy_failure_type`` is exactly ``classify_failure_type``'s output.
    """
    if (mode or resolve_bucketing_mode()) == "off":
        return None
    wf = str(workflow_name or "").strip()
    log_raw = str(log_excerpt or "")
    log = _normalize(log_raw)
    tests = [str(t) for t in (failing_tests or []) if str(t).strip()]
    legacy = classify_failure_type(wf, log_raw)
    bucket = _classify(legacy, wf.lower(), log, tests, str(conclusion or "").strip().lower())
    return FailureBucket(
        bucket=bucket,
        signature=_signature(bucket, wf, tests, log_raw),
        legacy_failure_type=legacy,
        agrees_with_legacy=bucket in LEGACY_BUCKETS and bucket == legacy,
    )
