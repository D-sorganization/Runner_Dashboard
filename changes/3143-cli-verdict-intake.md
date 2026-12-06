---
issue: 3143
summary: "Direct CLI sessions can POST an independent-review STAFF_RESULT; review-arm publishes it at the live head and does not arm (Repository_Management#3143). The caller principal's provider family must be known and differ from the PR author's, else 403 and nothing is published. The shared fleet App login is kept as provenance, so a PR it touched also refuses: every CLI lane can push under that one account, so no family comparison can prove independence there (#4900 FIX-NEEDED)."
dl_state: "in_review"
next_step: "Independent exact-head review, then merge."
title: "Direct CLI independent-review intake"
owner: "d-sorggeneralagent[bot]"
branch: "cursor/rm-3143-cli-verdict-intake"
paths: "`backend/routers/staff_review_arm.py`, `backend/staff/review_arm/cli_verdict.py`, `frontend/src/lib/openapi.json`"
---
