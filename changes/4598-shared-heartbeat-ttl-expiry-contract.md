---
issue: 4598
summary: "One shared heartbeat-TTL expiry contract for presence, claims, and lane holds, fenced by session epochs"
title: "Shared heartbeat TTL expiry contract (#4598)"
---

Presence, claims, job leases, lane holds, and board replay now share one expiry
contract (`coordination/lease_expiry.py`): a deadline instant is dead, a missing
deadline never expires, and malformed in-memory deadlines stay visible instead of
being silently dropped. Hub presence is epoch-fenced with a high-water tombstone, so
a delayed heartbeat carrying a dead epoch is refused (409 `expired: true`) instead
of reviving the owner; a same-holder acquire after TTL starts a new epoch rather than
silently renewing the dead one. Lifecycle metrics and the death-to-clear measurement
against the Child A baseline (#4595) remain follow-up work under #4598.
