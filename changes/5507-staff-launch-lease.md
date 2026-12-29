---
issue: 5507
summary: "Recheck the recorded issue lease after staff launch preparation so a run cannot start on an expired, released or superseded token."
branch: "codex/5507-staff-launch-lease"
paths: "backend/staff/runner.py,backend/staff/lease.py,backend/coordination/claims.py,tests/unit/test_staff_launch_lease.py"
---

Non-Cursor launches verify their recorded epoch immediately before spawning. Unbound runs and the Cursor preflight keep their existing behavior.
