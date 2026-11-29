#!/usr/bin/env python3
"""Run pre-PR local checks mirroring CI gates (RM-6, #3408).

AGENTS.md's synced PR Lifecycle rule says to run `python -m scripts.pre_pr`
before pushing. This repo had neither that module nor a shared
implementation, so the command failed outright. This is RD's local entry
point for that command: it composes the existing merge-gate mirror
(scripts.verify_merge_gates: API contract + secrets baseline) with the
conflict-marker scan (scripts.check_conflict_markers) that CI Standard's
required `quality-gate` runs via tests/test_no_merge_conflict_markers.py.

Repository_Management's own scripts/pre_pr.py additionally wires its
pr_cap_preflight and pr_closing_ref checks, which are RM-specific concepts
with no equivalent here, so this module is not a byte-for-byte copy.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from scripts import check_conflict_markers, check_pr_closing_board, queue_advisory, verify_merge_gates


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repository-root", type=Path, default=Path.cwd())
    parser.add_argument("--base", default="origin/main", help="Ref the PR will merge into")
    parser.add_argument("--bash", help="Bash executable for API contract check")
    parser.add_argument("--python", help="Python interpreter for API contract check")
    parser.add_argument(
        "--queue-advisory",
        action="store_true",
        help="Shadow the hold-label-gate merge_group check and record a prediction (#4684)",
    )
    parser.add_argument("--advisory-repo", help="owner/repo key for the advisory record")
    parser.add_argument("--advisory-record", type=Path, help="Append-only JSONL path for advisory records")
    args = parser.parse_args(argv)

    root_argv = ["--repository-root", str(args.repository_root)]
    gates_argv = [*root_argv, "--base", args.base]
    if args.bash:
        gates_argv += ["--bash", args.bash]
    if args.python:
        gates_argv += ["--python", args.python]
    gates_status = verify_merge_gates.main(gates_argv)
    markers_status = check_conflict_markers.main(root_argv)
    board_status = check_pr_closing_board.main([])

    # Opt-in merge-queue shadow advisory (#4684). Never affects the exit code:
    # it only records a pre-CI prediction for later comparison with CI.
    if args.queue_advisory:
        queue_advisory.run_pre_pr_advisory(
            repo=args.advisory_repo,
            record=args.advisory_record,
            repository_root=args.repository_root,
        )

    if gates_status or markers_status or board_status:
        return 1
    print("pre_pr: all local gates passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
