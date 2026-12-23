---
issue: 5304
summary: "CI-failure bucketing pilot PR 1 (shadow): deterministic bucket and cause fingerprint recorded beside the live failure type for each launched CI-fix dispatch (conflicts included); settles a RemediationPage test flake; routing, prompts, caps and locks are unchanged"
dl_state: "in_review"
next_step: "Collect 50+ shadow samples, then the kill-switched canary (#5305)"
branch: "hitman/ud-5304"
paths: "backend/ci_fix_shadow_buckets.py,backend/ci_fix_service.py,tests/api/test_ci_fix_shadow_buckets_5304.py,tests/test_ci_fix_shadow_buckets.py,frontend/src/pages/__tests__/RemediationPage.test.tsx"
---
