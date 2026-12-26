---
issue: 5408
summary: "Isolate synthetic CI-fix dispatch audit records and shadow samples from operator stores during pytest."
branch: "codex/5408-isolate-ci-fix-evidence"
paths: "tests/conftest.py, tests/api/test_ci_fix_service.py, tests/test_ci_fix_shadow_buckets.py"
---

The canary remains off. Exclude synthetic dispatches when checking the 50-sample gate on #5305. Existing operator records are unchanged.
