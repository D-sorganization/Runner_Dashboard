---
issue: 4976
summary: "automerge guard blocks fleet-main arms without an exact-head PASS and stops re-arming a head the merge queue ejected twice"
dl_state: "in_review"
next_step: "independent exact-head review of the lane PR, then arm via automerge_guard"
branch: "qwen-desk-3/4976-arm-stop-rule"
paths: "scripts/automerge_guard.py,backend/coordination/merge_shepherd.py,tests/unit/test_automerge_guard_stop_rules_4976.py"
---
