---
issue: 5087
summary: "Keep /api/fleet/status cold wait under 5s client timeout: lower fleet node probe read timeout to 3.0s so cold SWR wait is 4.0s, with regression test pinning wait below 5s"
paths: "backend/dashboard_config/timeouts.py,backend/fleet_status_cache.py,tests/api/test_fleet_status_probe_bound.py,tests/test_dashboard_config_constants.py"
---
