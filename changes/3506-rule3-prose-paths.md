---
issue: 3506
summary: "Anti-phantom Rule 3 extractor no longer treats prose slash-pairs (tests/gates, tests/source) as repo paths, clearing the false red that blocked PR 4777"
dl_state: "in_review"
next_step: "independent exact-head review of this branch, arm via automerge_guard, then re-run PR 4777 guard job so it turns green"
branch: "qwen-og-rd-4777/phantom-guard-prose-paths"
paths: "scripts/phantom_guard_issue_paths.py,tests/test_phantom_guard_issue_paths.py"
---
