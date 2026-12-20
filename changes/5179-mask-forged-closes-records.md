---
issue: 5179
summary: "Mask fenced blocks, HTML comments and inline code spans before scanning a PR body, so quoting the Closes template no longer satisfies the feat/fix rule; pr-body-lint now re-runs on reopened, synchronize, labeled, unlabeled and ready_for_review so the closes-waiver label can take effect, and the lint job is guarded against merge_group."
branch: "feat/issue-5179-closes-link-rollout"
paths: "scripts/check_pr_closes_link.py,tests/test_pr_closes_link.py,tests/test_pr_body_lint_workflow.py,.github/workflows/pr-body-lint.yml"
---
