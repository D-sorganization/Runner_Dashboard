---
issue: 5569
summary: "Keep claim deadlines representable in UTC and report the holder of an existing out-of-range lease without changing its expiry."
owner: "codex"
branch: "codex/5569-claim-deadlines"
paths: "backend/coordination/claim_state.py, tests/unit/test_claim_state_ttl_contract.py"
---

Invalid explicit deadlines leave the lease and decision log unchanged. An unrepresentable configured deadline falls back to 300 seconds. Existing stored deadlines retain their authority even when the conflict response must show a null expiry.
