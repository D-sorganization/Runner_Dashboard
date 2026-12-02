---
issue: 4850
summary: "fail closed when the fleet token or library intake signing key is missing"
dl_state: "in_review"
next_step: "independent exact-head review then arm"
branch: "qwen/rd-4850-fail-closed"
paths: "backend/identity.py, backend/library/intake.py, backend/routers/library_intake.py, backend/routers/fleet.py, backend/proxy_utils.py"
---

## Handoff

- Branch: `qwen/rd-4850-fail-closed`; PR targets `main` (ready, non-draft).
- Change: `require_fleet_peer` no longer falls open to `anonymous:tailnet` when
  `HUB_FLEET_TOKEN` is unset — unauthenticated fleet/coordination reads answer 401
  unless the caller is an authenticated principal, presents the fleet bearer, or is
  an enabled loopback GET. `library.intake` refuses to seal `vault_sensitive`
  content without a signing key (403-class refusal surfaced as HTTP 503); the
  hard-coded `runner-dashboard-intake-hmac-v1` fallback is deleted.
- The hub's own peer-pool probe now presents the fleet bearer
  (`proxy_utils.fleet_auth_headers`), matching `proxy_utils._safe_forward_headers`.
- Validation: `tests/api/test_fleet_peer_auth.py`, `tests/library/test_library_intake.py`,
  `tests/api/test_fleet_status_peer_concurrency.py` plus the migrated fleet-reader
  fixtures; ruff + mypy clean on touched files.
- Blockers: none. Deploy consequence for operators: every hub and spoke must set
  `HUB_FLEET_TOKEN` (docs/runbooks/hub-credentials.md updated).
