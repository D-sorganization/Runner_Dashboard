---
issue: 4942
summary: "CodeRequestsPage now forwards the dispatch tab's submit-intent Idempotency-Key to POST /api/v1/staff/requests, so a retried code-request dispatch reuses one key instead of creating a second request."
dl_state: "in_review"
next_step: "Independent exact-head review by another provider, then merge. Do not arm from this lane."
branch: "qwen-desk-3/4942-idempotency-key"
paths: "`frontend/src/pages/CodeRequestsPage.tsx`"
---
