---
issue: 5602
summary: "Reject work lease writes when a restored row disagrees with the latest accepted decision."
branch: "codex/5602-work-history"
paths: "backend/lane_exit.py, tests/coordination/test_work_lease_5278.py, tests/coordination/test_work_lease_stored_epochs.py, docs/coordination-api.md"
---

Reconcile the affected row with its decision log before retrying. No schema or recovery changes.
