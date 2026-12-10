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
from staff.gh_drain_gate_guard import inline_repo, parse_pr_create_args

_DRAFT_HINT = "Open it with --draft and leave it unarmed until active WIP drains."


def _strip_global_repo(argv: Sequence[str]) -> tuple[str | None, list[str]]:
    """Split leading global ``-R/--repo`` flags (valid before the subcommand) from ``argv``."""
    repo: str | None = None
    rest = list(argv)
    while rest:
        tok = rest[0]
        if tok in ("-R", "--repo") and len(rest) > 1:
            repo, rest = rest[1], rest[2:]
        elif inline_repo(tok) is not None:
            repo, rest = inline_repo(tok), rest[1:]
        else:
            break
    return repo, rest


def _activating_target(argv: Sequence[str]) -> tuple[str, str | None, str, list[str]] | None:
    """``(verb, repo, title, labels)`` when ``argv`` makes a PR active; ``None`` otherwise."""
    global_repo, args = _strip_global_repo(argv)
    if len(args) < 2 or args[0] != "pr":
        return None
    if args[1] == "create" and "--draft" not in args and "-d" not in args:
        repo, title, labels = parse_pr_create_args(args)
        return "create", repo or global_repo, title or "", labels
    if args[1] == "ready" and "--undo" not in args:
        flags = {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i] in ("-R", "--repo")}
        inline = [r for r in map(inline_repo, args) if r is not None]
        return "ready", next(iter([*flags.values(), *inline, *([global_repo] if global_repo else [])]), None), "", []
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
    verb, repo, title, labels = target
    if verb == "create" and classify_pr_create_exemption(title=title, labels=labels):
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
