---
issue: 5430
summary: "CI-fix shadow samples keep independent log classifications when the live classifier guesses a merge conflict."
owner: "codex"
branch: "codex/5430-shadow-conflict"
paths: "backend/ci_fix_service.py, backend/ci_fix_shadow_buckets.py, tests/api/test_ci_fix_shadow_buckets_5304.py"
---

Compare new samples with live types in the shadow summary. Explicit conflict dispatches still count. Existing rows and routing are unchanged. The canary remains gated on #5305.
