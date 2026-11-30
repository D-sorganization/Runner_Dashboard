---
issue: 4689
summary: "Grant board secretary chat scope, classify explicit blocked results and prefer codex for fleet watch"
---

Closes #4689.

**Decision 2A — fleet-watch provider ordering**: `config/staff_role_provider_chains.json`
already had `fleet-watch: ["codex", "claude", "cursor-agent"]`; confirmed correct, no change
needed.

**Board Top-5 — unchanged-head BLOCKED hardening**: a `pr-remediator` or `issue-remediator` run
that exits 0 while its `STAFF_RESULT` says `Blocked:` used to fall through to the success path, so
the loop was recorded green and re-dispatched unchanged (UD#15143). `classify_execution_result`
now fails it as `unchanged_head_blocked`, non-retryable, but only when the remote proves the run
delivered nothing: `staff.verification_push.deliverable_evidence` answers `False` solely when
GitHub reported neither a pull request on the run branch nor commits ahead of its base.

The rule sits inside the existing `rc == 0` branch, after the `environment_error` check, so a
sandbox/env failure still wins, a crashing run (`rc != 0`) keeps its real diagnostic class, and a
branch that did push something is left to the `#2171`/`#4492` verification path. A GitHub outage
yields `None` and never fabricates a failure, matching the module invariant that an unreachable
GitHub must not make a run look failed. The remediation text states that evidence instead of
asserting an unverified head.

`remote_deliverable_present` now delegates to the same helper, so the tri-state answer has one
source.

TDD: 13 tests in `tests/unit/test_board_secretary_4689.py` (red first: crash, environment_error,
open-PR, commits-ahead, outage, no-promised-PR and missing-branch cases all failed before the
change).
