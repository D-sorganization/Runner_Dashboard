---
issue: 4831
summary: "merge shepherd clears a stale manual dequeue when a newer independent exact-head PASS supersedes it"
dl_state: "in_review"
next_step: "non-Qwen independent exact-head review, then arm through the merge queue"
branch: "qwen-og-rd-4831"
paths: "backend/coordination/merge_shepherd.py,backend/coordination/merge_shepherd_exact_head.py,backend/coordination/merge_shepherd_pass.py,backend/coordination/merge_shepherd_requeue.py,tests/unit/test_merge_shepherd_dequeue_pass_supersede_4831.py,tests/unit/test_merge_shepherd_requeue_4658.py"
---

Branch qwen-og-rd-4831; suppression_detail and has_deterministic_failure_or_unauthorized_requeue take a superseding_pass_at stamp; owner unarmed and deterministic holds unchanged. Follow-up: scripts/automerge_guard.py re-queue gate calls the same evaluator without the stamp.
