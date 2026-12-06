---
issue: 4922
summary: "Treat a repeated session_start for an existing session as the stored event so SessionStart compact does not raise an activity sequence conflict."
dl_state: "in_review"
next_step: "Merge after CI is green; auto-deploy picks up main."
branch: "cursor/4922-session-start-compact"
---

SessionStart:compact re-emits session_start from a fresh process. The producer now keeps the stored event instead of ingesting a conflicting sequence.
