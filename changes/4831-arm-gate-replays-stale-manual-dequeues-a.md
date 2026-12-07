---
issue: 4831
summary: "arm gate replays stale manual dequeues against the certified PASS stamp"
---

HoldVerdict now carries pass_created_at and requeue_suppression_reason threads it
as superseding_pass_at into the canonical evaluator (same 72 h TTL as the planner,
imported not restated). \_login_provider resolves the bare GraphQL login shape, so
the shepherd's GitHub-surface approvals finally build the supersession stamp it
already accepts; RD#4807/UD#16080 replays, the shared-commit control, TTL expiry,
and the owner-unarmed veto are pinned in tests.
