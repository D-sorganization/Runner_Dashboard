---
issue: 4594
summary: "FleetClient.check_claim honours the hub's Retry-After on 503 (capped 10s, jittered) and no longer stacks request()'s own retry, so one claim check reaches the hub at most twice (#4594 review follow-up 5)"
paths: "clients/fleet/fleet_client.py,clients/fleet/fleet_validators.py,docs/coordination-api.md,tests/clients/test_fleet_client_retry_after_4594.py"
---
