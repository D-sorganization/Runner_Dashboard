"""Staff ``gh`` shim choke point for the fleet WIP cap (#5068, Board O5).

A PR becomes active on a non-draft ``gh pr create`` or a ``gh pr ready`` (the Tools#6307 path); both are counted
here. Drafts stay free. Unknown identity or unreadable GitHub refuses; ``GH_BYPASS_WIP_GATE=1`` overrides.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from coordination.drain_directive_gate import classify_pr_create_exemption
from coordination.wip_gate import UNKNOWN, admission, opening_identity
from coordination.wip_gate_report import Runner, gh_stdout, search_prs
from staff.gh_drain_gate_guard import parse_pr_create_args

_DRAFT_HINT = "Open it with --draft and leave it unarmed until active WIP drains."


def _activating_target(argv: Sequence[str]) -> tuple[str | None, str, list[str]] | None:
    """``(repo, title, labels)`` when ``argv`` makes a PR active; ``None`` otherwise."""
    if len(argv) < 2 or argv[0] != "pr":
        return None
    if argv[1] == "create" and "--draft" not in argv and "-d" not in argv:
        repo, title, labels = parse_pr_create_args(argv)
        return repo, title or "", labels
    if argv[1] == "ready" and "--undo" not in argv:
        flags = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i] in ("-R", "--repo")}
        inline = [tok.split("=", 1)[1] for tok in argv if tok.startswith("--repo=")]
        return next(iter([*flags.values(), *inline]), None), "", []
    return None


def check_wip_gate(
    argv: Sequence[str],
    real_gh: str,
    *,
    env: Mapping[str, str],
    run: Runner = subprocess.run,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return ``(allowed, error_message)``; only PR-activating commands are counted."""
    target = _activating_target(argv)
    if target is None or (env.get("GH_BYPASS_WIP_GATE") or "").strip() == "1":
        return True, ""
    repo, title, labels = target
    if argv[1] == "create" and classify_pr_create_exemption(title=title, labels=labels):
        return True, ""
    role = (env.get("STAFF_ROLE") or "").strip()
    identity = opening_identity("", [f"agent:{role}"]) if role else UNKNOWN
    try:
        view = [real_gh, "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]
        repo = repo or gh_stdout(view, run=run, env=env).strip()
        records = search_prs(f"org:{repo.split('/', 1)[0]} is:pr is:open", gh=real_gh, run=run, env=env)
        verdict = admission(records, repo, identity, at=now or datetime.now(UTC))
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return False, f"ERROR [wip-gate]: WIP gate unavailable ({type(exc).__name__}); refusing. {_DRAFT_HINT}"
    if verdict.allowed:
        return True, ""
    return False, (
        f"ERROR [wip-gate]: Refusing to activate a PR in {repo} for identity {identity!r}: {verdict.reason} "
        f"(fleet active {verdict.fleet_active}, repo active {verdict.repo_active}). {_DRAFT_HINT}"
    )
