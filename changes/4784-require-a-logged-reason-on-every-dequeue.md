---
issue: 4784
summary: "Require a logged reason on every dequeuePullRequest path and comment verified queue removals; gate arm_auto_merge and enqueue_stalled_pr with the #4678 unchanged-head requeue suppression so staff_pr_hygiene, merge shepherd and requeue_stalled_merges inherit it; recognize grok- and grok/ lane prefixes and grok-* author ids as the grok/xai provider family"
dl_state: "in_review"
next_step: "Independent exact-head review from a non-Qwen provider lane, then arm via automerge_guard"
branch: "qwen/rd-4784-queue-hygiene"
---
