---
issue: 5374
summary: "Merge a configured sibling-distro runner snapshot into runner_capacity and keep a peer pool's last-known-good metrics through a probe timeout"
dl_state: "in_review"
next_step: "Independent exact-head review of the sibling-snapshot merge and last-known peer metrics"
branch: "e2e-5374-sibling-runner-source"
paths: "backend/runner_capacity_sources.py,backend/server.py,backend/routers/fleet.py"
---

`runner_capacity` now merges the snapshots named in `RUNNER_EXTRA_SNAPSHOT`
(comma-separated) into `extra_runner_sources`, labelled per source, with
`combined_runner_counts` carrying local/extra/total separately. Local keys are
never overwritten; a missing, unreadable, invalid, undated or older-than-
`RUNNER_EXTRA_SNAPSHOT_MAX_AGE_S` file reads `status: unknown` with `None`
counts, so an absent sibling pool can neither look healthy nor inflate capacity.
`_fetch_peer_pool` keeps a pool's last-known-good metrics for
`RUNNER_DASHBOARD_PEER_LAST_KNOWN_S` (600 s) and replays them `status: offline`,
`metrics_stale: true` with their sample time, instead of a metric-less stub;
past the window the bare offline stub returns as before.

Not changed, and deliberately so: local slot allocation still works from the
local distro's own `state` counts. The sibling distro is not controllable from
this dashboard, so counting it into scheduling would over-allocate.

Deferred (host ops, not code): installing the five-minute timer inside the
`CT-NVMe` distro that writes its runner state to the shared path, and confirming
the live "ControlTower 2 of 6" reading on that Windows/WSL host — neither is
reproducible on this plain-Linux lane.
