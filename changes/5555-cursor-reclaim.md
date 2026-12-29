---
issue: 5555
summary: "Block Cursor issue launches without a recorded staff token and persist a reclaimed epoch before launch so staff cleanup can release it."
branch: "codex/5555-cursor-reclaim"
paths: "backend/coordination/cursor_dispatch_lease.py, backend/staff/store.py, backend/staff/run_schema.py, backend/staff/lease.py"
---

Required Cursor issue leases now fail closed if the staff ritual was skipped. Run-store conflicts and failed writes unwind the new claim and mirror. No schema or configuration changes.
