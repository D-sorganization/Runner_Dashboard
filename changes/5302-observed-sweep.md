---
issue: 5302
summary: "Reconcile fresh driver slot observations on lane-exit sweeps and signed wakes. Expire unconfirmed starts and offer the next compatible vacancy to unserved eligible e2e work."
next_step: "Send complete observations on the refill driver sweep and confirm the ordered slots before launching."
branch: "codex/5302-observed-sweep"
paths: "backend/coordination/refill_observations.py,backend/lane_exit.py,tests/test_lane_exit.py"
---
