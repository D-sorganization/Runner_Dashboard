---
issue: 4850
summary: "Trim-consistent fleet bearers; peer probes present the token; #4851 policy split kept"
dl_state: "in_review"
next_step: "Independent non-Codex exact-head review with auto-merge off."
branch: "qwen/rd-4850-fail-closed"
paths: "backend/identity.py, backend/middleware.py, backend/proxy_utils.py, backend/routers/fleet.py, backend/routers/library.py, backend/routers/agent_bus.py, backend/staff/dispatch_auth.py, backend/staff/on_behalf_of.py"
---

PR #4851 shipped fail-closed coordination reads while fleet telemetry stays
tailnet-public when `HUB_FLEET_TOKEN` is unset. Reversing that split needs an
owner ruling, so this PR keeps it; `require_fleet_peer` restores the
`allow_anonymous_when_unset=True` lane and `require_coordination_reader` stays
fail closed.

The live fixes here are the bearer-handling defects: outgoing and inbound
fleet bearers now drop surrounding whitespace identically, a whitespace-only
token is unset (a blank `Bearer ` can never authenticate as a fleet peer), and
the hub's peer-pool probe presents the configured bearer, so padded-token
deployments stop marking online peers offline with 401s.

The staff delegation gate was the last untrimmed compare of the same secret.
`hub_fleet_bearer_authenticated` read the raw `HUB_FLEET_TOKEN`, so a padded
deployment sent a stripped bearer that this gate then rejected, and a
whitespace-only token let a padded blank bearer pass. It now calls the shared
`identity.fleet_bearer_matches`, so the trusted-forwarder decision and
`require_fleet_peer` cannot disagree about one bearer. `sign_on_behalf_of` and
`verify_on_behalf_of` still key on the untrimmed token on purpose: trimming the
signing key would invalidate signed headers already in flight across nodes
during rollout, which needs an owner ruling rather than a drive-by change.

Three more gates compared the same secret against the raw environment value and
were repaired the same way: `require_library_peer`, the agent-bus register
authenticator `_fleet_or_writer`, and `require_staff_run_dispatch`. Each now
calls `identity.fleet_bearer_matches`, and `require_library_peer` asks
`identity.hub_fleet_token_configured` before answering 503 so "configured" means
the trimmed value everywhere. `tests/api/test_fleet_bearer_gate_consistency.py`
pins the invariant by feeding each gate the header that
`proxy_utils.fleet_auth_headers` actually puts on the wire, which is the shape
that regressed: a padded `HUB_FLEET_TOKEN` made those three routes reject the
hub's own bearer with 401s where the pre-PR code admitted it.
