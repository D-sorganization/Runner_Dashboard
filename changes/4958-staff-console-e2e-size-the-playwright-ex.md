---
issue: 4958
summary: "Staff Console e2e: size the Playwright expect and per-test timing budget to the contended self-hosted runner so slow fake-provider waits stop failing the required check"
---

Tolerance change (REVIEW.md, Evidence): `expect.timeout` 10s to 30s and the per-test
`timeout` 45s to 120s in `tests/e2e/staff/playwright.config.ts`. Evidence is the closed
flake issue #3861 (Staff Console e2e times out intermittently on fleet runners) and the
three consecutive CI runs recorded on this PR: four different tests tripped the 10s expect
ceiling, and the slowest passing test used 32.1s of the 45s per-test ceiling. The change
is pinned by `tests/frontend/test_staff_e2e_timeout_budget.py`.
