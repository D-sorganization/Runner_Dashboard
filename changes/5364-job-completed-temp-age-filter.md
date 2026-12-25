---
issue: 5364
summary: "Age filter the job-completed temp cleanup so it cannot wipe the next job's TMPDIR base or tool cache (#5364)"
---

`deploy/runner-hooks/job-completed.sh` used to delete every entry in
`<runner>/_work/_temp` except `_runner_file_commands`, immediately after each job.

On one runner host the next job starts two to five seconds after the previous one ends, so
that wipe landed inside the new job. Its `_temp/tmp` base (which is `TMPDIR`) vanished
mid-run, and pytest then failed every later test with `FileNotFoundError` on
`pytest-of-<user>/pytest-0`. Removing `_tool_cache` also broke persistent virtualenvs
kept in the workspace, whose interpreter symlinks point into it, giving
`FileNotFoundError: .../ci-venv/bin/python3`. That is the failure behind
Gasification_Model merge_group runs 51783174644 and 51783177136.

The hook now removes only entries older than `RUNNER_HOOK_TEMP_STALE_MINUTES`
(default 15), never touches `_tool_cache` or `_actions`, and judges the contents of
`tmp` rather than the `tmp` folder itself, so a `pytest-N` created seconds ago survives
inside an older `tmp`. The daily `runner-cleanup.sh` pass still retires the tool cache
by age (`TOOL_CACHE_DAYS=21`).
