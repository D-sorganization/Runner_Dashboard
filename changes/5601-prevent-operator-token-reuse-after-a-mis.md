---
issue: 5601
summary: "Prevent operator token reuse after a missing claim row"
branch: "subq/5601-claim-state-missing-row"
paths: "backend/coordination/claim_state.py, tests/unit/test_claim_state_missing_row_5601.py, docs/coordination-api.md"
---

The durable claim store now refuses claim, read and release for a key whose `issue_claims` row is
gone while its decision log holds an accepted epoch, and changes nothing on that path. Rejected-only
history still admits a first mint at epoch 1, and issue/PR keys stay independent.
