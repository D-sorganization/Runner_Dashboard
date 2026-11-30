---
issue: 3506
summary: "Anti-phantom Rule 3 extractor no longer treats prose slash-pairs (tests/gates, tests/source) as repo paths, clearing the false red that blocked PR 4777"
dl_state: "in_review"
next_step: "hub review-arm round 2 at the refreshed head needs a different-provider reviewer (the qwen head routes to the codex seat whose login guardrail forced the round-1 escalate) or an owner override; a binding verdict relay comes only from the hub, not from a lane automerge_guard arm. After merge, re-run PR 4777's guard job so it turns green."
branch: "qwen-og-rd-4777/phantom-guard-prose-paths"
paths: "scripts/phantom_guard_issue_paths.py,tests/test_phantom_guard_issue_paths.py"
---
