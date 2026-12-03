---
issue: 4886
summary: "Authenticated field-form current-head FIX-NEEDED/BLOCKED vetoes now hold queue admission and dequeue already-queued PRs; the shared fleet bot's objections bind while its approvals stay untrusted, and that bot can withdraw its own veto (RM#3152, GM#5994). A field-form veto binds only with the Commit in the same list, and fenced or quoted lists cannot re-pin a historical objection onto the live head."
---
