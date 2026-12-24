# Hub Fleet Token — Rotation Runbook

## Overview

`HUB_FLEET_TOKEN` is the intra-fleet bearer token used by spoke nodes when
proxying requests to the hub node. It replaces forwarding the caller's own
`Authorization` / `Cookie` / `X-API-Key` headers (issue #347).

## Setting the token

On both the **hub** and each **spoke** node:

```bash
# Generate a secure random token (32 bytes → 44 base64 chars)
HUB_FLEET_TOKEN=$(python3 -c "import secrets, base64; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode())")

# Add/update in the dashboard env file
echo "HUB_FLEET_TOKEN=${HUB_FLEET_TOKEN}" >> ~/.config/runner-dashboard/runner-dashboard.env

# Restart the dashboard service
sudo systemctl restart runner-dashboard
```

## Enforcement (issue #922)

The hub validates inbound `Authorization: Bearer <HUB_FLEET_TOKEN>` on
hub-reachable fleet-read routes via the `require_fleet_peer` dependency
(`backend/identity.py`). A request to a gated route is accepted when **either**:

- it carries valid operator credentials (a principal resolved from a service
  token or session), **or**
- it presents `Authorization: Bearer <HUB_FLEET_TOKEN>` matching the hub's
  configured token, compared with `hmac.compare_digest` (constant-time).

**Policy — fleet reads are token-gated only when a token is configured.**
When `HUB_FLEET_TOKEN` is **set** on the hub, an unauthenticated caller to a
gated fleet route receives `401`. When it is **unset** (single-node and
token-less deployments), fleet reads are tailnet-public and the dependency is a
no-op — preserving backward compatibility for that telemetry. Coordination
reads (`/api/coordination/*`, `require_coordination_reader`) are the exception:
an unset token fails closed, and an unauthenticated tailnet caller receives
`401` (#4850). To enforce the fleet trust boundary on the remaining telemetry
routes, set `HUB_FLEET_TOKEN` on the hub (and on every spoke, so their proxied
calls carry it).

**Token whitespace (#4850).** Both sides of the compare trim the token: the hub
strips surrounding whitespace before the constant-time compare, and intra-fleet
callers — proxied reads plus the hub's peer-status probes — send the trimmed
bearer. A whitespace-only value counts as unset, so a blank `Bearer ` can never
authenticate as a fleet peer.

> Currently gated: `GET /api/fleet/status`. Additional hub-reachable read routes
> are being brought under the same dependency; see issue #924 for the structural
> "all `/api/*` routes authenticated" follow-up.

## Rotation procedure

1. Generate a new token on the hub (see above).
2. Set `HUB_FLEET_TOKEN` on the hub **first** and restart it.
3. Update each spoke node one at a time and restart.
4. Verify connectivity with `GET /api/fleet/status` from each spoke.

**No downtime is required** — the old token continues to work on spokes
until each node is restarted with the new token, and hub nodes can be
configured to accept both tokens during the transition window if needed.

## Security notes

- Rotate at least every 90 days, or immediately if the token is suspected compromised.
- The token is a symmetric shared secret; protect it like an API key.
- Never commit `HUB_FLEET_TOKEN` to the repository; store it in the env file
  (which is excluded by `.gitignore`).
- Fleet-token comparison uses a constant-time digest comparison.
- If not set, no `Authorization` header is injected for intra-fleet calls and
  non-coordination fleet-read routes remain tailnet-public. Coordination reads
  still fail closed.

## CI runner fleet credential (issue #5314)

The CI Standard `consistency` gate runs `fleetctl`, which reads its bearer only
from `FLEET_API_TOKEN` in the job environment. On each runner host:

1. Mint a token for a **dedicated CI principal** (see
   [connect.md](../agents/connect.md)). Every job on the host can read it, so
   never reuse an agent's personal token. It must be able to read
   `/api/coordination/briefing` and `/api/v1/memory/context-pack`.
2. Store it: `bash deploy/configure-env-vars.sh set RUNNER_FLEET_API_TOKEN`.
   `RUNNER_FLEET_API_URL` is optional and defaults to `HUB_URL`.
3. Run `deploy/setup.sh` or `deploy/deploy-host.sh`. Provisioning verifies both
   endpoints, writes `/etc/runner-dashboard/runner-fleet.env` (root, mode 600)
   and **fails the deploy** if the token is missing or rejected.
4. Restart the runner units in a quiet window (`deploy/heal-host.sh`); systemd
   reads the file only when a unit starts.

To rotate, repeat steps 1–4. A rejected token never replaces a working file.
