#!/usr/bin/env python3
"""CLI for agent repo worktree hygiene (default dry-run)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
# The self-heal installer copies this script away from the repo, so use the deployed backend.
if not _BACKEND.is_dir() and os.environ.get("RUNNER_DASHBOARD_DEPLOY_DIR"):
    _BACKEND = Path(os.environ["RUNNER_DASHBOARD_DEPLOY_DIR"]) / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from agent_worktree_hygiene import (  # noqa: E402
    DEFAULT_MIN_AGE_HOURS,
    DEFAULT_PROTECTED_REPOS,
    DEFAULT_PROTECTED_WORKTREES,
    discover_repo_checkouts,
    plan_agent_worktree_prune,
)
from scratch_clone_hygiene import (  # noqa: E402
    DEFAULT_SCRATCH_MIN_AGE_HOURS,
    DEFAULT_TASK_FOLDER_MIN_AGE_HOURS,
    plan_aged_task_folders,
    plan_scratch_clones,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prune stale agent git worktrees under fleet repo checkouts.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Remove eligible worktrees (default is dry-run logging only).",
    )
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=DEFAULT_MIN_AGE_HOURS,
        help=f"Minimum worktree directory age (default {DEFAULT_MIN_AGE_HOURS}).",
    )
    parser.add_argument(
        "--repo-root",
        action="append",
        default=[],
        help="Additional directory to scan for repo checkouts (repeatable).",
    )
    parser.add_argument(
        "--protect",
        action="append",
        default=[],
        help="Extra protected worktree basename tokens (repeatable).",
    )
    parser.add_argument(
        "--protect-repo",
        action="append",
        default=[],
        help="Extra repo whose worktrees are never removed (repeatable; adds to the built-in private repos).",
    )
    parser.add_argument(
        "--scratch-root",
        action="append",
        default=[],
        help="Directory such as /tmp whose git clones and aged task folders are scanned (repeatable). "
        "Eligible paths are removed only with --apply.",
    )
    parser.add_argument(
        "--scratch-min-age-hours",
        type=float,
        default=DEFAULT_SCRATCH_MIN_AGE_HOURS,
        help=f"Minimum idle time of a scratch clone (default {DEFAULT_SCRATCH_MIN_AGE_HOURS}).",
    )
    parser.add_argument(
        "--task-folder-min-age-hours",
        type=float,
        default=DEFAULT_TASK_FOLDER_MIN_AGE_HOURS,
        help=f"Minimum age of the newest file in a task folder (default {DEFAULT_TASK_FOLDER_MIN_AGE_HOURS}).",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    apply = bool(args.apply)
    if os.environ.get("AGENT_WORKTREE_HYGIENE_APPLY", "").strip().lower() in {"1", "true", "yes"}:
        apply = True
    extra = [Path(p).expanduser() for p in args.repo_root]
    protected = DEFAULT_PROTECTED_WORKTREES + tuple(args.protect)
    checkouts = discover_repo_checkouts(extra)
    report = plan_agent_worktree_prune(
        checkouts,
        apply=apply,
        min_age_hours=float(args.min_age_hours),
        protected=protected,
        protected_repos=DEFAULT_PROTECTED_REPOS + tuple(args.protect_repo),
    )
    scratch_roots = [Path(p).expanduser() for p in args.scratch_root]
    if scratch_roots:
        protected_repos = DEFAULT_PROTECTED_REPOS + tuple(args.protect_repo)
        report["scratch"] = {
            "clones": plan_scratch_clones(
                scratch_roots,
                apply=apply,
                min_age_hours=float(args.scratch_min_age_hours),
                protected_repos=protected_repos,
            ),
            "task_folders": plan_aged_task_folders(
                scratch_roots,
                apply=apply,
                min_age_hours=float(args.task_folder_min_age_hours),
            ),
        }
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
