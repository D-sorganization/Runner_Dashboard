---
issue: 4788
summary: "merge guard: a proven mergeQueueEntry read-back now settles a disarm instead of the route exit codes; the dequeuePullRequest GraphQL error is no longer masked by the REST 404; _revoke_rest_arm dequeues the entry its own REST arm created; the shepherd honours an in-budget Retry-After and checkpoints armed-PR pagination"
dl_state: "in_review"
next_step: "independent exact-head review by a non-qwen provider, then arm via automerge_guard --arm"
branch: "qwen/rd-4788-dequeue-404-masking"
---
