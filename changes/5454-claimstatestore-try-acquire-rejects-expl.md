---
issue: 5454
summary: "ClaimStateStore.try_acquire rejects explicit TTLs that cannot produce a finite future deadline at the sampled clock, leaving row/token/log unchanged; env TTL keeps safe fallback"
---
