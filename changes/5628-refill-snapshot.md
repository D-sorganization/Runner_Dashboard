---
issue: 5628
summary: "Read the refill census and lane exits in one SQLite snapshot so a delayed exit cannot make an occupied slot appear free in a sweep or signed wake."
next_step: "Check both refill delivery paths after deployment. No schema or configuration change is required."
branch: "codex/5628-refill-snapshot"
paths: "backend/coordination/refill_observations.py,tests/test_lane_exit.py,docs/coordination-api.md"
---
