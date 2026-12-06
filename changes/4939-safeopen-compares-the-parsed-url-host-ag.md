---
issue: 4939
summary: "safeOpen compares the parsed URL host against a trusted host set instead of string prefixes, so http://localhost.evil.example and http://localhost@evil.example are blocked while http://localhost:8321/path stays allowed."
dl_state: "in_review"
next_step: "Independent non-Qwen exact-head review, then arm via automerge_guard."
branch: "qwen-og-rd-4939/safe-open-origin"
paths: "`frontend/src/components/formatters.ts`, `frontend/src/components/__tests__/formatters.test.ts`"
---
