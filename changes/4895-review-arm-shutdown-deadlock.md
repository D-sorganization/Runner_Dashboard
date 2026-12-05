---
issue: 4895
summary: "review-arm: register the shutdown hook outside _lock so a start after the SIGTERM sweep began no longer self-deadlocks (CI shard stalled at 99%)"
---
