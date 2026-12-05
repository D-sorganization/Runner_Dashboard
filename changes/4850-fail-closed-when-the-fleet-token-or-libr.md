---
issue: 4850
summary: "Require authentication on gated fleet telemetry when the fleet token is unset"
dl_state: "in_review"
next_step: "Independent non-Codex review with auto-merge off."
branch: "qwen/rd-4850-fail-closed"
paths: "backend/identity.py, backend/middleware.py, backend/routers/fleet.py, backend/proxy_utils.py"
---

PR #4851 already shipped fail-closed coordination reads and vault-sensitive
intake. This follow-up requires authentication on gated fleet telemetry as well
and sends the configured fleet bearer with peer status probes.

Outgoing bearers and the inbound compare both drop surrounding whitespace. A
whitespace-only token is unset, so a blank bearer cannot authenticate.
