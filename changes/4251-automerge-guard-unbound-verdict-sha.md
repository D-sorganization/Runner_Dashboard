---
issue: 4251
summary: "automerge_guard Signal 5 now holds an independent FIX-NEEDED whose cited SHA matches neither the PR head nor any head in its recorded history, so a verdict typo can no longer be retired by a later PASS; stale objections pinned to real past heads keep their existing self-clear"
branch: "qwen/bob-rec3-verdict-sha-bind"
paths: "shared_scripts/independent_exact_head_review.py,scripts/automerge_guard.py,tests/test_independent_exact_head_review.py,tests/unit/test_automerge_guard_verdict_sha_typo_4324.py"
---
