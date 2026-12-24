---
issue: 5332
summary: "exact-head guard: independence compares the bare model id, so a provider-prefixed copy of the author's own model never counts as an independent PASS (PR 5334 review fix; slash grammar landed via #5333)"
dl_state: "in_review"
next_step: "independent exact-head review of this merge-guard change, then arm; no author-side arming"
branch: "qwen/rdguard-slash-model-id"
paths: "shared_scripts/independent_exact_head_review.py,vendor/rm-sync-4315/shared_scripts/independent_exact_head_review.py,backend/staff/independent_exact_head_verdict.py,tests/unit/test_exact_head_model_id_slash.py"
---
