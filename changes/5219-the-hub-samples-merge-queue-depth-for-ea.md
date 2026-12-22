---
issue: 5219
summary: "The hub samples merge-queue depth for each fleet repo every 5 minutes into a 30-day SQLite history; failed samples store nothing, so gaps stay gaps"
dl_state: "in_review"
next_step: "independent review"
branch: "hitman/ud-5219"
paths: "backend/coordination/overload.py, backend/coordination/queue_depth_history.py"
---
