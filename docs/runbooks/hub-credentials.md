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

**Policy — fleet reads always fail closed (#4850).** An unauthenticated caller
to a gated fleet route receives `401`, whether or not `HUB_FLEET_TOKEN` is
configured: when the token is **set** a caller can present it as the fleet
bearer; when it is **unset** no bearer can authenticate, so fleet and
coordination reads are simply refused — they are never tailnet-public. The
retired #922 fallback ("no token → dependency is a no-op") let any tailnet
caller read coordination data from token-less nodes. Set `HUB_FLEET_TOKEN` on
the hub **and every spoke** (spokes then carry it on proxied and peer calls via
`proxy_utils.fleet_auth_headers`). Single-node development can keep working
without a token by setting `DASHBOARD_LOOPBACK_AUTH=1`, which admits only
credential-free GET/HEAD from a real loopback peer.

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
  every gated fleet-read route answers `401` to unauthenticated callers (#4850)
  — configure the token on every hub and spoke.
- The same token doubles as the **library intake signing key**: vault-sensitive
  intake refuses to seal (`503`) while `HUB_FLEET_TOKEN` is unset (#4850).
