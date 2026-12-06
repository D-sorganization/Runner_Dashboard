---
issue: 4850
summary: "Trim-consistent fleet bearers; peer probes present the token; #4851 policy split kept"
dl_state: "in_review"
next_step: "Independent non-Codex exact-head review with auto-merge off."
branch: "qwen/rd-4850-fail-closed"
paths: "backend/identity.py, backend/middleware.py, backend/routers/fleet.py, backend/proxy_utils.py"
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
