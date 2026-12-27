---
issue: 5480
summary: "Reject coerced and out-of-range work lease integers before an item lookup or decision log write."
branch: "codex/5480-work-lease-integers"
paths: "backend/lane_exit.py,tests/coordination/test_work_lease_5278.py,docs/coordination-api.md"
---

Callers must send integer item numbers, TTLs and expected epochs. Invalid claim or release input returns HTTP 422 without writing to SQLite.
