---
issue: 5468
summary: "Reject work lease releases that present a migration placeholder. Preserve the holder and deadline until expiry so a new run can claim the next epoch."
next_step: "After merge and green main CI, verify the deployed SHA on the hub and nodes."
owner: "codex"
branch: "codex/5468-migrated-lease-release"
paths: "backend/lane_exit.py,tests/coordination/test_work_lease_5278.py"
---
