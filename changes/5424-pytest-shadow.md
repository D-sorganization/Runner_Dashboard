---
issue: 5424
summary: "CI-fix shadow samples retain pytest collection and setup errors and complete parameter IDs, without changing live dispatch."
owner: "codex"
branch: "codex/5424-pytest-shadow"
paths: "backend/ci_fix_shadow_buckets.py, tests/api/test_ci_fix_shadow_buckets_5304.py"
---

Validate new samples through the read-only shadow summary. Existing rows are unchanged. The canary remains gated on #5305.
