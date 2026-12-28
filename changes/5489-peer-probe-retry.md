---
issue: 5489
summary: "Retry a timed-out fleet status, live node or staff board read once before reporting stale or offline capacity. Check direct node liveness via /livez alongside the retry and flag missing metrics as stale. Retain the last direct metrics timestamp and resource pressure for the same endpoint until fresh metrics arrive. Keep cached staff boards visible but exclude them from automatic placement until refreshed. Discard the cached board when its peer denies access."
branch: "codex/5489-peer-probe-retry"
paths: "backend/peer_probe.py,backend/routers/fleet.py,backend/server.py,backend/staff/fleet.py,backend/staff/failover_dispatch.py,tests/api/test_peer_timeout_retry.py,tests/api/test_fleet_status_probe_bound.py"
---
