---
issue: 4802
summary: "scripts/automerge_guard.py now parses the pull-request Reviews API alongside issue comments, matching backend/staff/review_arm/armer.py and the merge shepherd. An approval filed only as a review no longer dequeues an eligible head, and a formal CHANGES_REQUESTED objection can no longer be armed over. Unreadable or unproven review history still refuses the arm."
dl_state: "in_review"
next_step: "independent exact-head review by a non-Qwen provider, then arm through the merge queue"
title: "guard reads the Reviews surface for exact-head verdicts"
branch: "qwen/night-rd-4802"
---
