---
issue: 5639
summary: "Check work lease deadlines against accepted grants so a partial restore cannot undo a renewal with the same timestamp."
next_step: "Verify the deployed SHA on every hub writer. Older writers omit the new nullable log field. Earlier decisions retain the previous checks until the next grant."
branch: "codex/5639-grant-deadline"
paths: "backend/lane_exit.py,tests/coordination/test_work_lease_5278.py,tests/coordination/test_work_lease_stored_epochs.py,docs/coordination-api.md"
---
