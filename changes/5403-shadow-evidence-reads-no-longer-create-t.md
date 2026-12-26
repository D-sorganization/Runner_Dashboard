---
issue: 5403
summary: "Shadow evidence reads no longer create the store or install its schema: a missing path returns the empty summary without touching the filesystem, existing stores open with a mode=ro SQLite URI, and counts, cross-tab and recording span now come from a single snapshot statement. First-write initialization and the remediation scope check are unchanged; unrelated or corrupt databases surface the existing 503."
dl_state: "in_review"
next_step: "Independent exact-head review, then arm via safe_arm_pr.py"
branch: "feat/runner_dashboard-5403-live"
paths: "backend/ci_fix_shadow_buckets.py,tests/api/test_ci_fix_shadow_readonly_5403.py"
---
