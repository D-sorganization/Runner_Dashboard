---
issue: 5586
summary: "Keep a dismissed session expiry closed until a current authenticated request succeeds, including after a refresh. Ignore stale, public and alternate-auth successes."
owner: "codex"
branch: "codex/5586-session-recovery"
paths: "frontend/src/lib/api.ts, frontend/src/lib/fetchGuards.ts, frontend/src/lib/sessionExpired.ts"
---

Verified with mocked API responses at desktop and phone widths. One refresh covers concurrent failures and a cloned response does not trigger another replay.
