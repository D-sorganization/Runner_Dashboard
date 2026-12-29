---
issue: 5593
summary: "Refuse to restart work lease epochs when the decision log has accepted history but the durable row is missing."
branch: "codex/5593-retain-work-epochs"
paths: "backend/lane_exit.py, tests/coordination/test_work_lease_5278.py, docs/coordination-api.md"
---

Restore the missing row and its matching log together before retrying the affected key. Rejected attempts alone still allow the first claim.
