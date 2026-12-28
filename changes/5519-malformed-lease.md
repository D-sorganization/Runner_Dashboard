---
issue: 5519
summary: "Block staff launches and skip lease release when a recorded token is invalid, including values SQLite would convert to a valid epoch."
branch: "codex/5519-malformed-lease"
paths: "backend/coordination/claim_state.py,backend/coordination/claims.py,backend/staff/lease.py,backend/staff/run_schema.py,backend/staff/store.py,tests/unit/test_claim_token_contract_5301.py,tests/unit/test_staff_launch_lease.py"
---

Staff and coordination validate the same positive SQLite integer range. Malformed bindings remain distinct from unbound legacy runs. Launch records lease_blocked and cleanup leaves the live claim untouched. Oversized positive tokens on release still return HTTP 409 without contacting the mirror.
