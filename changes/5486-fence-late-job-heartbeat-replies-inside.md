---
issue: 5486
summary: "Fence late job heartbeat replies inside the durable SQLite write: renew only when the stored row still matches the verified snapshot, fence and deadline; reject expired/superseded renewals with StaleFenceError and leave durable records unchanged."
---
