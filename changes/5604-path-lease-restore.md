---
issue: 5604
summary: "Prevent an older path lease row from authorizing a duplicate epoch or reviving a released token."
branch: "codex/5604-path-history"
paths: "backend/path_lease_store.py, tests/test_path_leases_api.py, tests/coordination/test_path_lease_atomicity_5278.py, tests/coordination/test_path_lease_epochs_5567.py, docs/coordination-api.md"
---

Reconcile a conflicting path lease row with its latest accepted decision before retrying. No schema change is required.
