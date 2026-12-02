# Merge Shepherd comment pagination investigation (RD 4844)

[Run 46756502926 / job 143033381521](https://github.com/D-sorganization/Runner_Dashboard/actions/runs/46756502926/job/143033381521)
ran main at a2858757 (PR 4839) on 2026-12-01. Its output reports
`incomplete_comment_history` for RD 4807, RD 4836 and UD 16080.
PR 4839 cleared the guard-audit `manual_dequeue` suppression; it did not
complete comment history.

## Exact fetch path

`.github/workflows/merge-shepherd.yml` invokes
`python3 scripts/merge_shepherd_pass.py --repo-root "$GITHUB_WORKSPACE" --json`.
The driver's `_graphql` walks open PRs and armed PRs and enriches removal
checks. The original `_OPEN_PR_NODE_SELECTION` in
`backend/coordination/merge_shepherd_pass.py` requests:

```graphql
comments(last: 10) {
  pageInfo { hasPreviousPage hasNextPage }
  nodes { body createdAt author { login } }
}
```

There was no comment cursor or subsequent comment request. `evidence_from_node`
sets `comments_truncated`; `suppression_detail` retains a possible off-page
owner/Barb instruction through `incomplete_comment_history`. Increasing a
window or bypassing that veto would leave the bug or weaken holds.

## Read-only capture

The exact original PR node selection was replayed through `gh api graphql`.
These are reconstructed run inputs, not archived historical raw payloads:
the job logs contain verdicts, not comment payloads. REST IDs below were
matched by timestamp/body to the GraphQL results. Both PRs have no comments
newer than the run; both replayed connections returned `hasPreviousPage: true`
and `hasNextPage: false`. Bodies could have been edited since the run; no
historical-body equivalence is claimed. Raw GraphQL/REST captures and the job
log are retained locally in `_tmp/shepherd-pagination-4844` outside the checkout.

| PR       | Head prefix | Total | Returned | Older omitted |
| -------- | ----------- | ----: | -------: | ------------: |
| RD 4807  | 381f8759    |    21 |       10 |            11 |
| UD 16080 | 346ddf12    |    23 |       10 |            13 |

Returned RD 4807 comments, oldest first:

| Comment ID | Created UTC          | Kind               |
| ---------- | -------------------- | ------------------ |
| 7312577688 | 2026-12-01T13:24:46Z | independent review |
| 7313985571 | 2026-12-01T14:16:39Z | guard dequeue      |
| 7313986681 | 2026-12-01T14:16:42Z | guard disarm       |
| 7314979605 | 2026-12-01T14:52:53Z | guard dequeue      |
| 7314980650 | 2026-12-01T14:52:55Z | guard disarm       |
| 7317865826 | 2026-12-01T16:35:44Z | guard dequeue      |
| 7317866362 | 2026-12-01T16:35:45Z | guard disarm       |
| 7321182431 | 2026-12-01T18:35:20Z | independent review |
| 7322427975 | 2026-12-01T19:13:36Z | review relay       |
| 7325794065 | 2026-12-01T21:07:58Z | independent review |

Returned UD 16080 comments, oldest first:

| Comment ID | Created UTC          | Kind          |
| ---------- | -------------------- | ------------- |
| 7287575557 | 2026-11-30T18:15:21Z | guard dequeue |
| 7287576529 | 2026-11-30T18:15:24Z | guard disarm  |
| 7288008558 | 2026-11-30T18:32:50Z | guard dequeue |
| 7288009082 | 2026-11-30T18:32:52Z | guard disarm  |
| 7290490666 | 2026-11-30T20:09:20Z | guard dequeue |
| 7290491131 | 2026-11-30T20:09:21Z | guard disarm  |
| 7294781962 | 2026-11-30T23:09:35Z | guard dequeue |
| 7294782337 | 2026-11-30T23:09:36Z | guard disarm  |
| 7318355715 | 2026-12-01T16:51:37Z | guard dequeue |
| 7318356273 | 2026-12-01T16:51:38Z | guard disarm  |

Guard notes are by d-sorggeneralagent; review/relay notes by d-sorgclaudeagent.
UD 16080's newest page consists entirely of guard audit notes. Neither complete
REST history contains an older hold/retry phrase candidate. RD 4836 also
replayed as truncated, but its newest comment at 22:45:02Z postdates the run,
so that replay is not presented as its historical ten-comment page.

## Fix and validation

Fetch older comments using `last: 100, before: $after`, starting at the snapshot
start cursor. Prepend pages chronologically. Accept completion only with terminal
pagination, stable total count and unique IDs matching that count. Missing
metadata, duplicate IDs, cursor loops, budget exhaustion and fetch errors retain
the original truncated connection. The walk is bounded to 20 iterations per PR.
Veto, hold, retry and bounce evaluators are unchanged.

TDD RED: the driver regression expected 12 comments but received 10 before
production edits. GREEN: the regression and comment-pagination tests pass,
alongside the existing exact-head, failed-check bounce, requeue and hold tests.
No arm, disarm, approval or queue mutation was invoked on RD 4807, RD 4836
or UD 16080.

The fixed read-only live replay retrieved all 21 / 23 comments respectively,
with both stitched pagination flags false. GitHub's older backward pages returned
`hasNextPage: true` because the newer comments were already in hand; this is
covered by the pagination regression rather than treated as unread history.
