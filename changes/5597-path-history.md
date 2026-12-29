---
issue: 5597
summary: "Prevent path lease checks and acquisitions from treating a missing row as a vacancy after an accepted decision."
branch: "codex/5597-path-history"
paths: "backend/path_lease_store.py, tests/test_path_leases_api.py, tests/coordination/test_path_lease_threads_5452.py, docs/coordination-api.md"
---

Reconcile the affected row and its history together before retrying. A rejected first attempt still permits a new claim.
