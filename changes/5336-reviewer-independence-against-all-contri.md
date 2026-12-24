---
issue: 5336
summary: "automerge guard: reviewer independence is judged against every contributing lane (per-commit author login, model and provider family), not the latest commit trailer; an identical bare model id is never laundered by the reviewer App's provider family"
dl_state: "in_review"
next_step: "independent exact-head review of this merge-guard change, then arm; no author-side arming"
branch: "e2e-5336-contributor-independence"
paths: "shared_scripts/independent_exact_head_review.py,scripts/automerge_guard.py,tests/test_independent_exact_head_review.py,tests/test_automerge_guard.py"
---
