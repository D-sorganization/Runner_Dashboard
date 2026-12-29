---
issue: 5415
summary: "Reject duplicate scheduled run IDs before fetching logs for the 24-hour Merge Shepherd coverage check."
next_step: "Verify a full day of live coverage under #5367."
owner: "codex"
branch: "codex/5415-shepherd-run-ids"
paths: "scripts/check_merge_shepherd_24h.py, tests/unit/test_shepherd_run_metadata_5400.py"
---

The checker requires a unique positive run ID for each scheduled tick in the window, including live runs. No scheduling or run-age thresholds changed.
