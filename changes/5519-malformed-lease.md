---
issue: 5519
summary: "Block staff launches and skip lease release when a recorded token is invalid, including values SQLite would convert to a valid epoch."
branch: "codex/5519-malformed-lease"
paths: "backend/staff/lease.py,backend/staff/store.py,tests/unit/test_staff_launch_lease.py"
---

Malformed bindings remain distinct from unbound legacy runs. Launch records lease_blocked and cleanup leaves the live claim untouched.
