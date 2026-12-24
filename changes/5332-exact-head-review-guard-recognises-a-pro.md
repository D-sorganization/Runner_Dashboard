---
issue: 5332
summary: "exact-head review guard recognises a provider-qualified (slash) reviewer model id, so a valid cross-family PASS stops ejecting PRs from the merge queue (RM#3307)"
dl_state: "in_review"
next_step: "independent exact-head review of this merge-guard change, then arm; no author-side arming"
branch: "qwen/rdguard-slash-model-id"
paths: "shared_scripts/independent_exact_head_review.py,backend/staff/independent_exact_head_verdict.py,tests/unit/test_exact_head_model_id_slash.py"
---
