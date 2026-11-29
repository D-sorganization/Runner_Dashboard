---
issue: 3048
summary: "restore the epic skip in issue-remediator auto-dispatch (Board D3), lost in #4725, and cover type:epic"
dl_state: "in_review"
next_step: "exact-head CI, then arm through automerge_guard"
owner: "claude"
branch: "staff/issue-remediator-3048-66dc0e"
paths: "backend/staff/scheduler_issue_pick.py,tests/unit/test_scheduler_issue_pick_epic_3048.py"
---

# Issue Remediator was auto-dispatched to an epic again

Board Decision D3 (owner-approved 2026-11-24) makes `epic`-labelled issues ineligible for
`issue-remediator` auto-dispatch. #4657 implemented it by adding `"epic"` to
`ISSUE_REMEDIATOR_SKIP_LABELS`. #4725 (provider-marker auto-restore, #4564 slice 2) was
squashed from a stale base and dropped that line along with its regression test, so the
scheduler picked epic #3048 for the 2026-11-28 night pass.

This change restores `"epic"`, adds `"type:epic"` (#3048 carries both labels), and moves the
regression test into its own module, `tests/unit/test_scheduler_issue_pick_epic_3048.py`.
That way an edit to the #4650 lock tests cannot take it out again.
