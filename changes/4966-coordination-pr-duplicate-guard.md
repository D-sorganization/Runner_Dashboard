---
issue: 4966
summary: "Coordination API gains a pre-open duplicate PR check (GET /api/coordination/pr-duplicates) and a merge-triggered twin closer (POST /api/coordination/pr-duplicates/supersede), so lanes stop opening second PRs for the same closing scope and survivors are closed once one merges."
dl_state: "in_review"
next_step: "Independent exact-head review, then arm via automerge_guard."
branch: "qwen-desk-4/4966-pr-duplicates"
paths: "backend/coordination/pr_duplicates.py,backend/coordination/gh_cli.py,backend/coordination/models.py,backend/coordination/briefing.py,backend/routers/coordination.py,docs/coordination-api.md,frontend/src/lib/openapi.json,tests/api/test_coordination_pr_duplicates.py"
---
