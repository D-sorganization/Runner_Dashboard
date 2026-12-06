---
issue: 4893
summary: "Run the private-topology pytest lane on PR heads that change docs/project."
---

Drain follow-up: `tests/unit/test_scheduler_retry_wp16.py::test_watchdog_waits_for_orphan_then_expires`
evicted this PR from the merge queue on 2026-12-05 and 2026-12-06 (`assert None == 'stalled'`) because
it relied on the watchdog daemon thread snapshotting the orphan within the fake parent's 0.2 s
lifetime and on a 3 s verdict deadline. The test now synchronises on the parent reporting the orphan
pid and on the watchdog having tracked it before the leader is terminated, so the same invariant is
covered without the sub-second race.

