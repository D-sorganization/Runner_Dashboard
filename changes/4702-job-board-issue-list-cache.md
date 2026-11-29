---
issue: 4702
summary: "Serve the job-board open-issues listing through a shared single-flight TTL cache bounded by the caller's remaining deadline, so GET /api/coordination/jobs stops re-paginating GitHub on every request and degrades to a marked-incomplete board instead of a bare 503."
---

The listing fetch, claim checks and the response deadline now share one
read-through implementation (`backend/coordination/single_flight_cache.py`) that
keeps concurrent readers on a single upstream call, refuses to serve a value
written by a load that predates an invalidation, and drops a fallback listing once
it is older than `JOB_BOARD_ISSUE_LIST_MAX_STALE_SECONDS`. The board stays
advisory: claiming still re-fetches the issue and re-checks the lease uncached, so
an incomplete listing can omit work but never authorise it.
