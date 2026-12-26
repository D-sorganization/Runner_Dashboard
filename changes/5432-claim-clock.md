---
issue: 5432
summary: "Durable claims evaluate expiry and start the new TTL after SQLite grants the write lock, including on busy retries."
owner: "codex"
branch: "codex/5432-claim-clock"
paths: "backend/coordination/claim_state.py, tests/coordination/test_claim_state_lease_log_5278.py"
---

Check for a new claim token when a waiter crosses the previous deadline. No schema or caller changes. Remaining lease consolidation is tracked by #5278.
