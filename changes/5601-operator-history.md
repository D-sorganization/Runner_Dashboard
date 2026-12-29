---
issue: 5601
summary: "Prevent operator claim token reuse when accepted history survives a missing claim row."
branch: "codex/5601-operator-history"
paths: "backend/coordination/claim_state.py, backend/routers/coordination.py, tests/coordination/test_claim_stored_epochs.py, tests/coordination/test_claim_state_lease_log_5278.py, tests/api/test_coordination_release_token_required_5278.py, docs/coordination-api.md"
---

The lease clock starts after the claim and history lookup so an expired token cannot renew during that wait. Reconcile the missing row with its decision log before retrying a claim or release. No schema migration is required.
