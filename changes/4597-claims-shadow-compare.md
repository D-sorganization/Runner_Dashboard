---
issue: 4597
summary: "GET /claims logs a bounded read-only mirror shadow compare (parity, freshness, fail-open timeout) and still returns the GitHub/RM answer."
dl_state: "in_review"
next_step: "Independent review of the unarmed PR. Live GET /claims cutover stays on #4597."
title: "Claims GET shadow compare"
owner: "qwen"
branch: "qwen/fix-rd-4882-successor"
paths: "backend/coordination/claims_shadow.py, backend/routers/coordination.py, tests/api/test_claims_shadow_compare.py, docs/coordination-api.md"
---
