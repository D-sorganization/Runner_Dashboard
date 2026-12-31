"""Staff run failure classification and remediation hints (SC-A6, Issue #1297).

Maps raw process exits, watchdog signals, stderr/stdout streams, and provider
patterns into actionable failure classifications and deduplicated attention items.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from staff.adapter_failure import adapter_failure_classification, contains_unknown_model
from staff.adapters import _extract_text

if TYPE_CHECKING:
    from staff.store import RunRecord

NO_RESULT_ERROR = "agent exited 0 without a STAFF_RESULT line"

ALLOWED_FAILURE_CLASSES = frozenset(
    {
        "auth_expired",
        "cli_missing",
        "cli_outdated",
        "config",
        "provider_capacity",
        "provider_error",
        "providers_exhausted",
        "quota_exhausted",
        "rate_limited",
        "needs_input",
        "timeout",
        "stalled",
        "lease_blocked",
        "orphaned",
        "orphaned_queued",
        "workspace_error",
        "environment_error",
        "unkillable",
        "unknown",
        "no_result",
    }
)

ENVIRONMENT_ERROR_PATTERNS = (
    "bwrap: no permissions to create new namespace",
    "shell execution fails before running any command",
    "sandbox mode is enabled but not available",
)

LOGIN_COMMANDS: dict[str, str] = {
    "claude": "CLAUDE_CONFIG_DIR=~/.config/runner-dashboard/claude claude auth login",
    "codex": "codex login --device-auth",
    "cursor-agent": "cursor-agent login",
    "antigravity": "agy",
    "gemini": "gemini login",
    "grok": "grok login --device-auth",
    "grok_cli": "grok login --device-auth",
    "grok-cli": "grok login --device-auth",
    "ollama": "systemctl --user start ollama",
    "claude-ollama": "systemctl --user start ollama",
}


@dataclass(frozen=True)
class FailureClassification:
    """Structured failure diagnosis with retry semantics and remediation hint."""

    failure_class: str
    retryable: bool
    remediation: str
    error: str = ""
    question: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_class": self.failure_class,
            "retryable": self.retryable,
            "remediation": self.remediation,
            "error": self.error,
            "question": self.question,
        }


CLI_OUTDATED_RE = re.compile(
    r"^\s*error: (?:unknown option|unknown argument|unrecognized arguments?|unexpected argument).*$",
    re.IGNORECASE | re.MULTILINE,
)

_ERROR_LINE_MARKERS = (
    "error",
    "fatal",
    "failed",
    "rate limit",
    "too many requests",
    "quota",
    "usage limit",
    "exceeded",
    "resource_exhausted",
    "overloaded",
    "http 4",
    "http 5",
    "stderr",
)


def error_exit_stream_for_classification(*, error_message: str = "", output_text: str = "") -> str:
    """Lines that look like provider errors — not echoed prompt/tool output (#4272)."""
    chunks: list[str] = []
    if error_message.strip():
        chunks.append(error_message.strip())
    for raw_line in (output_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if any(marker in lower for marker in _ERROR_LINE_MARKERS):
            chunks.append(line)
    return "\n".join(chunks)


_ADAPTER_STATUS_MARKERS = (
    "at capacity",
    "overloaded",
    "usage limit",
    "quota",
    "resource_exhausted",
    "unknown model",
    "model not found",
    "invalid model",
    "unsupported model",
    "no such model",
)


def adapter_classification_stream(*, error_message: str = "", output_text: str = "") -> str:
    """Error stream plus provider capacity/quota/unknown-model lines.

    The adapter-marker lines are unioned in even when generic error lines
    exist: an unknown-model line next to a plain "command failed" line must
    still reach the adapter classifier (#5645 review), not be masked by it.
    """
    stream = error_exit_stream_for_classification(error_message=error_message, output_text=output_text)
    lines: list[str] = [line for line in stream.splitlines() if line.strip()]
    seen = set(lines)
    for raw_line in (output_text or "").splitlines():
        line = raw_line.strip()
        if not line or line in seen:
            continue
        lower = line.lower()
        if any(marker in lower for marker in _ADAPTER_STATUS_MARKERS) or contains_unknown_model(line):
            lines.append(line)
            seen.add(line)
    return "\n".join(lines)


UPGRADE_COMMANDS: dict[str, str] = {
    "claude": "npm install -g @anthropic-ai/claude-code@latest",
    "codex": "npm install -g @openai/codex@latest",
}


def _login_command(provider: str) -> str:
    return LOGIN_COMMANDS.get(provider, f"{provider} login")


def _upgrade_command(provider: str) -> str:
    return UPGRADE_COMMANDS.get(provider, f"upgrade the {provider} CLI")


def environment_error_remediation(provider: str, node: str) -> str:
    """Actionable fix for sandbox / namespace failures on the worker node."""
    if provider == "codex":
        return (
            f"Codex bubblewrap sandbox cannot create Linux user namespaces on {node}. "
            "On WSL2 add `[boot]` `sysctl.kernel.unprivileged_userns_clone=1` to `/etc/wsl.conf` and "
            "restart WSL (`wsl --shutdown`). Staff runs invoke `codex exec --sandbox workspace-write`; "
            "a top-level `sandbox` key in `~/.codex/config.toml` is ignored by `codex exec`—use CLI flags "
            "or the `[features]` section documented for your installed Codex version."
        )
    return (
        f"Provider {provider} could not start its command sandbox on {node}; inspect bubblewrap/WSL "
        "user-namespace settings on the worker."
    )


def classify_cli_below_floor(provider: str, found: str, required: str) -> FailureClassification:
    """``cli_outdated`` for a CLI whose installed version is below the adapter's minimum (#1680).

    The preflight twin of the rejected-option branch below: same class, same upgrade command.
    Pre: ``found`` and ``required`` are non-empty version strings.
    """
    assert found and required, "found and required versions must be non-empty"  # noqa: S101
    return FailureClassification(
        failure_class="cli_outdated",
        retryable=False,
        remediation=(
            f"{provider} CLI {found} < required {required}; upgrade the CLI on this node "
            f"(run `{_upgrade_command(provider)}` in the dashboard service's environment)."
        ),
        error=f"{provider} CLI {found} is older than the minimum supported {required}",
    )


def _extract_last_line_text(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for raw_line in reversed(lines):
        candidate = raw_line
        if candidate.startswith("{") and candidate.endswith("}"):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    extracted = _extract_text(parsed)
                    if extracted.strip():
                        candidate = extracted.strip()
            except Exception:
                pass
        cand_lines = [cl.strip() for cl in candidate.splitlines() if cl.strip()]
        if cand_lines:
            return cand_lines[-1]
    return ""


def classify_run_failure(
    provider: str,
    exit_code: int,
    *,
    output_text: str = "",
    error_message: str = "",
    watchdog_failure_class: str = "",
    watchdog_error: str = "",
    result_line: str = "",
    machine: str = "",
) -> FailureClassification:
    """Classify a failed staff run and provide actionable remediation guidance.

    Pre: provider is non-empty string.
    Post: returned FailureClassification.failure_class is in ALLOWED_FAILURE_CLASSES.
    """
    node = machine or "local node"

    # 1. Watchdog-driven failures
    if watchdog_failure_class == "timeout":
        msg = watchdog_error or "Execution wall-clock timeout exceeded."
        return FailureClassification(
            failure_class="timeout",
            retryable=True,
            remediation=f"Run timed out (timeout: {msg}); will retry if retry policy allows.",
            error=msg,
        )
    if watchdog_failure_class == "stalled":
        msg = watchdog_error or "Idle timeout exceeded (no output produced)."
        return FailureClassification(
            failure_class="stalled",
            retryable=True,
            remediation=f"Run stalled ({msg}); will retry if retry policy allows.",
            error=msg,
        )
    if watchdog_failure_class == "unkillable":
        msg = watchdog_error or "Process group could not be terminated after grace period."
        return FailureClassification(
            failure_class="unkillable",
            retryable=False,
            remediation=f"Process on node {node} could not be terminated; manual check required.",
            error=msg,
        )
    if watchdog_failure_class == "orphaned" or error_message == "orphaned":
        return FailureClassification(
            failure_class="orphaned",
            retryable=False,
            remediation=f"Run orphaned across dashboard restart on node {node}; inspect worktree.",
            error="orphaned across restart",
        )

    combined = f"{error_message}\n{output_text}".strip()
    lower = combined.lower()
    error_stream = error_exit_stream_for_classification(error_message=error_message, output_text=output_text)
    error_lower = error_stream.lower()

    if any(pat in lower for pat in ENVIRONMENT_ERROR_PATTERNS):
        detail = _extract_last_line_text(output_text) or error_message or "sandbox/environment failure"
        return FailureClassification(
            failure_class="environment_error",
            retryable=False,
            remediation=environment_error_remediation(provider, node),
            error=detail,
        )

    # 2. Check for needs_input: exit 0 without STAFF_RESULT and ending in a question
    if exit_code == 0 and not result_line:
        last_line = _extract_last_line_text(output_text)
        if last_line.endswith("?"):
            return FailureClassification(
                failure_class="needs_input",
                retryable=False,
                remediation=f"Agent paused asking: {last_line}",
                error=f"agent paused asking: {last_line}",
                question=last_line,
            )
        # Exited 0 without result and not asking a question
        return FailureClassification(
            failure_class="no_result",
            retryable=False,
            remediation="Process exited 0 without emitting STAFF_RESULT or question.",
            error=NO_RESULT_ERROR,
        )

    adapter_row = adapter_failure_classification(
        provider,
        adapter_classification_stream(error_message=error_message, output_text=output_text),
    )
    if adapter_row is not None:
        fc, retryable, remediation, error = adapter_row
        return FailureClassification(
            failure_class=fc,
            retryable=retryable,
            remediation=remediation,
            error=error,
        )

    # 3. CLI Missing
    cli_missing_patterns = (
        "command not found",
        "not recognized as an internal or external command",
        "executable file not found",
        "no such file or directory",
        "filenotfounderror",
    )
    if any(pat in lower for pat in cli_missing_patterns) and (provider in lower or exit_code in (127, 2)):
        return FailureClassification(
            failure_class="cli_missing",
            retryable=False,
            remediation=f"Install `{provider}` on node {node} and ensure it is in PATH.",
            error=f"Executable for {provider} not found on node {node}",
        )

    # 3b. CLI Outdated: adapter passes a flag the installed CLI doesn't support
    # Match only the argument parser's own "error: ..." line, so a transcript that merely
    # mentions these words is not misread as an outdated CLI.
    outdated_line = CLI_OUTDATED_RE.search(combined)
    if outdated_line:
        rejected = outdated_line.group(0)
        option_match = re.search(r"['\"](--[\w-]+)['\"]", rejected) or re.search(r"(--[\w-]+)", rejected)
        option = option_match.group(1) if option_match else "the rejected option"
        upgrade_cmd = _upgrade_command(provider)
        return FailureClassification(
            failure_class="cli_outdated",
            retryable=False,
            remediation=(
                f"The {provider} CLI on node {node} is too old for option {option}; "
                f"run `{upgrade_cmd}` in the dashboard service's environment."
            ),
            error=f"{provider} CLI on node {node} rejected option {option}",
        )

    # 3c. Provider / account configuration (unsupported model on ChatGPT Codex seat)
    if provider == "codex" and "model is not supported when using codex with a chatgpt account" in lower:
        return FailureClassification(
            failure_class="config",
            retryable=False,
            remediation=(
                "Codex rejected the model for this ChatGPT-account seat. Set an explicit "
                "`model` on the run, or update `config/staff_provider_defaults.json` "
                "(codex default is gpt-6-luna) so the runner passes `-m`/`--model` and "
                "does not rely on ~/.codex/config.toml."
            ),
            error=_extract_last_line_text(output_text) or error_message or "unsupported Codex model",
        )

    # 4. Authentication / OAuth Expired
    auth_patterns = (
        "401 oauth access token has expired",
        "401 unauthorized",
        "unauthorized",
        "token expired",
        "authentication expired",
        "session expired",
        "missing organization in id_token claims",
        "please run claude auth login",
        "please login",
        "auth login",
        "not authenticated",
        "auth error",
        "invalid api key",
        "cursor-agent login",
        "grok login",
        "authentication failed",
    )
    if any(pat in lower for pat in auth_patterns):
        login_cmd = _login_command(provider)
        return FailureClassification(
            failure_class="auth_expired",
            retryable=False,
            remediation=f"Run `{login_cmd}` on node {node}.",
            error=f"Authentication expired for {provider} on node {node}",
        )

    # 4d. Provider model / seat capacity (Codex, Claude, agy)
    capacity_patterns = (
        "selected model is at capacity",
        "model is at capacity",
        "model at capacity",
        "capacity limit",
        "all models are at capacity",
    )
    if any(pat in lower for pat in capacity_patterns):
        detail = _extract_last_line_text(output_text) or error_message or "provider capacity exhausted"
        return FailureClassification(
            failure_class="provider_capacity",
            retryable=True,
            remediation=(
                f"Provider {provider} reported model capacity; retry with a configured fallback provider "
                f"if the role declares one."
            ),
            error=detail,
        )

    # 5. Rate limits (error stream only — never tool/prompt echoes)
    rate_patterns = (
        "rate limit",
        "rate_limit_exceeded",
        "too many requests",
        "overloaded_error",
        "resource_exhausted",
        "quota exceeded",
    )
    from staff.adapter_failure import _rate_limit_signal  # noqa: PLC0415

    rate_hit = _rate_limit_signal(error_lower) or (
        "disk quota" not in error_lower and any(pat in error_lower for pat in rate_patterns)
    )
    if rate_hit:
        return FailureClassification(
            failure_class="rate_limited",
            retryable=True,
            remediation=f"Provider {provider} rate limit reached; back off before retry.",
            error=f"Rate limit exceeded on {provider}",
        )

    # 6. Lease Blocked / Claims Conflict
    lease_patterns = (
        "lease already held",
        "claim rejected",
        "409 conflict",
        "failed to acquire lease",
        "lease conflict",
    )
    if any(pat in lower for pat in lease_patterns):
        return FailureClassification(
            failure_class="lease_blocked",
            retryable=True,
            remediation="Target work item is currently leased by another agent; await release.",
            error="Lease acquisition blocked",
        )

    # 7. Workspace / Git errors
    workspace_patterns = (
        "already checked out at",
        "fatal: not a git repository",
        "worktree already exists",
        "no space left on device",
        "disk quota exceeded",
    )
    if any(pat in lower for pat in workspace_patterns):
        return FailureClassification(
            failure_class="workspace_error",
            retryable=False,
            remediation=f"Workspace or git failure on node {node}; inspect local git/disk state.",
            error="Workspace error on worker node",
        )

    # 8. Provider / Server Error
    provider_patterns = (
        "500 internal server error",
        "502 bad gateway",
        "503 service unavailable",
        "504 gateway timeout",
        "connection refused",
        "failed to connect to ollama",
        "ollama connection refused",
    )
    if any(pat in lower for pat in provider_patterns) or re.search(r"\b50[0-4]\b", lower):
        detail = output_text.strip()[:150] or error_message or "server or connection error"
        return FailureClassification(
            failure_class="provider_error",
            retryable=True,
            remediation=f"Provider {provider} returned a server or connection error ({detail}); retryable.",
            error=f"Provider service failure ({provider})",
        )

    # 9. Fallback / Unknown
    last_lines = [line for line in output_text.splitlines() if line.strip()][-20:]
    snippet = " | ".join(last_lines) if last_lines else (error_message or f"Exit code {exit_code}")
    if len(snippet) > 300:
        snippet = snippet[-300:]
    return FailureClassification(
        failure_class="unknown",
        retryable=False,
        remediation=f"Unclassified failure: {snippet}",
        error=error_message or f"Exited with code {exit_code}",
    )


def attention_item_for_run(run: RunRecord) -> dict[str, Any]:
    """Project a run into the shared flat summary-attention schema."""
    return {
        "id": run.id,
        "role": run.role,
        "provider": run.provider,
        "machine": run.machine,
        "repo": run.repo,
        "target_ref": run.target_ref,
        "status": run.status,
        "error": run.error,
        "failure_class": getattr(run, "failure_class", ""),
        "retryable": getattr(run, "retryable", False),
        "remediation": getattr(run, "remediation", ""),
    }


def format_attention_items(runs: list[RunRecord]) -> list[dict[str, Any]]:
    """Format and deduplicate attention items for staff summary.

    Auth expiry on any node creates one deduplicated attention item naming the node,
    provider, and the exact sign-in command (SC-A6).
    """
    items: list[dict[str, Any]] = []
    auth_groups: dict[tuple[str, str], list[RunRecord]] = {}

    for r in runs:
        if r.status not in ("failed", "blocked"):
            continue
        failure_cls = getattr(r, "failure_class", "")
        if failure_cls == "auth_expired":
            key = (r.machine, r.provider)
            auth_groups.setdefault(key, []).append(r)
        else:
            items.append(attention_item_for_run(r))

    # Insert deduplicated auth_expired attention items
    for (node, provider), grouped_runs in auth_groups.items():
        first = grouped_runs[0]
        login_cmd = _login_command(provider)
        items.append(
            {
                "id": f"auth-expired-{node}-{provider}",
                "role": first.role,
                "provider": provider,
                "machine": node,
                "repo": first.repo,
                "target_ref": first.target_ref,
                "status": "failed",
                "failure_class": "auth_expired",
                "retryable": False,
                "error": f"Authentication expired for {provider} on {node}",
                "remediation": f"Run `{login_cmd}` on node {node}.",
                "affected_runs": [run.id for run in grouped_runs],
            }
        )

    return items
