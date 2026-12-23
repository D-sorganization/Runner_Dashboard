---
issue: 5292
summary: "paginate published-release discovery past the first 15 entries with typed outcomes, deterministic ranking and input validation"
dl_state: "in_review"
next_step: "independent exact-head review, then owner-side safe_arm_pr arm"
branch: "feat/runner_dashboard-5292-slice-12231120"
paths: "deploy/node_auto_deploy/release_discovery.py, deploy/node-auto-deploy.py, tests/deploy/test_release_discovery_pagination.py"
---

16 new tests green at head; three mutation probes (bool guard, cycle guard, cap off-by-one) each re-fail their test; adjacent deploy suites 118 passed.
