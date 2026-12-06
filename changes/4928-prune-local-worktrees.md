---
issue: 4928
summary: "Add a dry-run-default pruner for local worktrees and branches that skips dirty trees, live processes, protected names, a denylisted checkout, and release branches."
dl_state: "in_review"
next_step: "Call the script from the daily routine with an explicit -Root. This session does not arm."
owner: "cursor-agent"
branch: "cursor/4928-prune-local-worktrees"
paths: "scripts/prune_local_worktrees_and_branches.ps1, tests/test_prune_local_worktrees_and_branches.py"
---
