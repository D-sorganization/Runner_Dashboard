---
issue: 5598
summary: "Record release pagination retry delays in the test harness while verifying that failed fetches discard partial pages."
branch: "codex/5598-pagination-retries"
paths: "tests/deploy/test_release_gh_pagination.py"
---

The release script still requests 5, 10 and 20 seconds of backoff. Only the test substitutes a recorder for sleep.
