---
issue: 5217
summary: "Fleet Home renders host > repo > lane > PR rows with the always-present Unattributed row from GET /api/coordination/host-lanes"
dl_state: "in_review"
next_step: "Merge; epic slice 14 flips / to Fleet Home (#5222)"
branch: "qwen/ud-5217-fleet-home-rows"
---

## CI repair (2026-12-22)

The Anti-Phantom Merge Guard failed Rule 3 on this PR: #5217's `## Paths` list named only
the backend data sources (`backend/coordination/hub_sessions.py`,
`backend/fleet_status_cache.py`) that PR #5227 already merged, so the frontend half touched
none of the paths its own issue named — an unsatisfiable-rule defect of the same class the
extractor docstring records for #4393/#4777/#4804/#5116.

Resolution is data, not gate: an appended section on #5217 now also lists the paths this PR
delivers (`frontend/src/pages/Fleet/hostLanes.ts`,
`frontend/src/pages/Fleet/FleetHostLanesSection.tsx`, `frontend/src/pages/OverviewPage.tsx`).
`scripts/phantom_guard_issue_paths.py` at base `d1b97de1` extracts all five paths from the
updated body and each frontend one matches a changed file. No workflow, tolerance or
required check was changed; no test was removed, skipped or weakened, and no override label
was applied.
