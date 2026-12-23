---
issue: 5292
summary: "paginate published-release discovery past the first 15 entries with typed outcomes, deterministic ranking and input validation"
dl_state: "in_review"
next_step: "independent exact-head review, then owner-side safe_arm_pr arm"
branch: "feat/runner_dashboard-5292-slice-12231120"
paths: "deploy/node_auto_deploy/release_discovery.py, deploy/node-auto-deploy.py, tests/deploy/test_release_discovery_pagination.py"
---

18 new tests green at head (also under `python -O`); adjacent deploy suites 93 passed at this head.

Fix round 2 against head `4d5bff45`: (a) draft releases are now dropped before ranking and tag dedupe (`REASON_DRAFT`), so a newer draft sharing a tag can no longer evict the published build `pick_release_assets` needs; (b) `test_newer_draft_sharing_a_published_tag_cannot_hide_the_published_build` is red at `4d5bff45` (`[100] != [99]`) and green after the fix; (c) `test_main_hands_the_page_2_release_to_pick_release_assets` drives `main()` itself — red on the pre-fix `list_releases` closure (`release assets missing after ready evaluation`, exit 1), green with the paginated walk.
