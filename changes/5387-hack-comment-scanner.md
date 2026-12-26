---
issue: 5387
summary: "ci: add a report-only diff-only scanner for unlinked HACK/WORKAROUND/KLUDGE/DO NOT TOUCH comments"
dl_state: "in_review"
next_step: "Merge the PR; arm nothing from this lane."
branch: "subq/5387-hack-comment-scanner"
paths: "scripts/ci/hack_comment_scanner.py,tests/test_hack_comment_scanner.py,.github/workflows/ci-standard.yml"
---

Report-only during the 2-week burn-in; per-rule --disable toggle. Findings print as GitHub warnings and exit 0.
