# Fleet Coordination API

> Operator and agent playbook: [Operating the Fleet Through the Dashboard](operating-the-fleet-through-the-dashboard.md).

Issues #1229 and #1244 (hardening), epic #1192. One HTTP surface on every dashboard node through which any agent — Claude Code,
Codex, Gemini CLI, Grok Bot, staff runs, humans — sees who is working on what, exchanges messages, claims
issues and gets a pre-work briefing. Priorities (`/api/priorities`) are a sibling surface.

Code: `backend/routers/coordination.py` (routes), `backend/coordination/` (logic).

## Principles

- **No second message store.** Presence and messages stay on the Repository_Management board issue
  (#1576) through RM `scripts/agent_communicate.py`; leases stay as issue comments plus `claim:*` labels
  through RM `scripts/check_agent_claim.py`, `post_agent_lease.py` and `release_agent_lease.py`. The
  dashboard runs those scripts as subprocesses (`<STAFF_RM_PYTHON> -m scripts.<name>` with `cwd` =
  `STAFF_RM_ROOT`) and never imports RM code. The subprocess helper `coordination/rm_scripts.py` is shared
  with the staff lease ritual (`staff/lease.py`) and the usage export.
- **JSON everywhere, with `generated_at`.** Reads never fail because RM or GitHub does: they return HTTP 200
  with `{"available": false, "reason": "..."}`. Writes that the RM script rejects return **502** with
  `detail: {error, guidance}` taken from the script.
- **Cached board reads.** Board reads are cached in-process for 60 s. `list --all-repos` is used when RM
  supports it (one GitHub read serves every repository); otherwise the dashboard calls `list` once per fleet
  repository (`COORDINATION_REPOS`, comma separated, or every staff role's `repos:` plus
  Repository_Management) and merges the results; that fallback cannot see sessions in other repositories, so
  it is always `complete: false` with a warning (RM #1704 adds `--all-repos`). Every write clears the cache and
  bumps a generation counter, so a read that started before the write is never cached after it; concurrent
  cache misses share one board read.
- **Bounded board reads.** One board _read_ is killed at `rm_scripts.READ_TIMEOUT_SECONDS` (15 s — the
  deadline `GET /sessions` already honors, not the 120 s `DEFAULT_TIMEOUT`), so a stalled GitHub
  round-trip can no longer occupy a worker long after every caller answered; that mismatch is what turned
  a slow board into fleet-wide 35 s stalls (#4702). A failed read then answers from the last snapshot with
  `stale: true, complete: false` and a fatal read warning: listings keep their rows, presence checks still
  fail closed. Writes keep `DEFAULT_TIMEOUT`, because killing `gh api` after GitHub accepted the comment
  turns a delivered LANE_EVENT into a duplicate retry.
- **Advisory presence, binding claims.** Presence is advisory. A claim held by anyone but this agent and
  session is a 409.

## Authentication

| Kind   | Dependency                    | Accepted callers                                                                                                                                            |
| ------ | ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Reads  | `require_coordination_reader` | A fleet-read principal, the `HUB_FLEET_TOKEN` bearer when set, or an enabled loopback reader. An unset token fails closed (401); the tailnet is not public. |
| Writes | `require_coordination_writer` | A principal with scope `coordination.write` (presets `bot`, `operator`, `admin`), or the loopback orchestrator peer when `DASHBOARD_LOOPBACK_AUTH=1`.       |

- The shared `HUB_FLEET_TOKEN` is **not** a write credential. Mint one bot service token per agent so every
  write is attributable.
- A principal without the scope gets 403; no credentials gets 401.
- Writes need the CSRF header `X-Requested-With: XMLHttpRequest`, bearer callers included.
- `agent` may be omitted from a write body when the caller is a bot principal: it defaults to the principal's
  agent (below). Otherwise a missing `agent` is a 422.
- `/api/coordination/` is in `_ALT_AUTH_EXEMPT_PREFIXES` (like `/api/staff/`) so fleet-token readers are not
  stopped by the structural perimeter; every route carries its own dependency.

### Impersonation rules

| Caller                                                             | May act as agent                         | May use session                        |
| ------------------------------------------------------------------ | ---------------------------------------- | -------------------------------------- |
| Bot principal `agent-<name>` (role `bot`)                          | only `<name>` (another `agent` is a 403) | only ids starting `<name>-` (else 403) |
| Bot principal not named `agent-<name>`                             | none: every coordination write is a 403  | none                                   |
| Human or bot with role `operator` / `admin`; loopback orchestrator | any agent in the RM roster               | any                                    |

**Session naming convention:** a session id is `<agent>-<unique suffix>`, e.g. `codex-20260923-1045` or
`claude-issue-1244`, and must match RM's identifier rule `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`. Mint one bot
token per agent with principal id `agent-<agent>` (`agent-codex`, `agent-claude`, ...). The rule applies to
coordination writes only; other `coordination.write` users (e.g. `PUT /api/priorities/directives`) are
unaffected.

## Request contracts

| Field       | Rule                                                                                                          |
| ----------- | ------------------------------------------------------------------------------------------------------------- |
| `repo`      | repository name `^(?:owner/)?[A-Za-z0-9][A-Za-z0-9._-]{0,99}$`; an `owner/` prefix is stripped, `..` rejected |
| `session`   | RM `_IDENTIFIER` `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` (also `to` and `message_id`)                            |
| `agent`     | `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` and in RM's roster (`shared_scripts.agent_identity.AGENT_IDS`)            |
| `issue`     | integer > 0                                                                                                   |
| `text`      | 1–4000 characters, not blank, no control characters except newline and tab                                    |
| `ttl_hours` | 0.1–8 (default 2)                                                                                             |
| `branch`    | `^[A-Za-z0-9][A-Za-z0-9._/@+-]{0,199}$`                                                                       |
| `paths`     | ≤ 50 entries, each ≤ 300 characters, not starting with `-`                                                    |
| `goals`     | ≤ 20 pairs; keys match RM `_IDENTIFIER`; outcomes 1–250 printable characters on one line                      |
| `to`        | a session id or `*` (everyone in `repo`)                                                                      |
| `intent`    | 1–200 printable characters on one line, not starting with `-` (default `implement`)                           |
| `reason`    | 1–300 printable characters on one line (claim release)                                                        |

Unknown body fields are rejected (422). "One line of printable text" excludes CR, LF, NEL, U+2028/2029 and every
other non-printable character: RM writes `intent` and `reason` into the lease comment, and a line break there
could forge an `<!-- agent-lease v1 -->` block. The roster is read once from the RM checkout
(`python -c "from shared_scripts.agent_identity import AGENT_IDS"`) and cached; when RM cannot answer, a static
copy (including `gemini` and `cursor-agent` from RM #1707) is used and the read is retried after 5 minutes.

For `POST /api/coordination/leases/claim`, send the PR's full `head_sha` when `item_type` is `pr`.
Use 40 lowercase hexadecimal characters for a new claim, a reclaim after expiry or a renewal.
A missing or malformed PR head returns **422** before the service writes a lease or log entry.
A renewal with a different valid head returns **409** `head_mismatch` when the holder and token match.
Issue leases may omit `head_sha`.

## Endpoints

### `GET /api/coordination/sessions?repo=`

Board sessions (all repositories, optional case-insensitive `repo` filter) merged with this fleet's staff runs
in flight (the same fan-out as `/api/staff/summary`).

```json
{
  "available": true,
  "complete": true,
  "sessions": [
    {
      "session": "s-42",
      "agent": "codex",
      "repo": "Tools",
      "issue": 42,
      "branch": "feat/x",
      "paths": ["a.py"],
      "goals": { "api": "ship" },
      "expires": "…",
      "at": "…",
      "source": "board"
    }
  ],
  "staff_runs": [
    {
      "id": "run-1",
      "role": "night-watch",
      "provider": "claude",
      "machine": "Desk",
      "repo": "Tools",
      "target": "#5",
      "status": "running",
      "started_at": "…",
      "source": "staff"
    }
  ],
  "messages": [],
  "conflicts": [],
  "warnings": [],
  "generated_at": "…"
}
```

`complete: false` with `warnings` means the board read was partial — coordination is degraded, not the
repository free.

### `POST /api/coordination/sessions/register`

Body `{session, role, provider, machine, repo?, target?, ttl_hours?}` registers or heartbeats a hub-local lane
session (for example Cursor cloud agents) in the in-memory hub registry. Sessions are merged into
`GET /api/coordination/sessions` with `source: "hub"`. Requires `coordination.write`; bot principals may only
register sessions whose id starts with `<agent>-` (same impersonation rules as presence). Returns
`{ok, session, generated_at}` where `session` includes computed `expires`.

### `GET /api/coordination/host-lanes`

Read-only Fleet Home rows (#5217): `{hosts, unattributed, prs_available, warnings, generated_at}`.

- `hosts[]` is `{host, online, stale, _sampled_at, sample_label, repos}`; `repos[]` is `{repo, lanes, prs}` and
  each lane lists its open `prs`. A lane links to a PR in the same repo by branch, by issue, or by the PR or
  issue number in its `target`.
- `unattributed.repos` is always present. It holds lanes whose machine is missing or matches no host, and open
  PRs that no live lane links to. Hub sessions are in memory, so after a hub restart that work shows here.
- An offline host keeps the last `_sampled_at` this hub saw. `sample_label` is ready to display and reads
  `No sample since hub start` when there is none.
- Each source is bounded and fails alone: `warnings` names it and the other rows still render.
  `prs_available: false` means PR links are unknown, not that there are none.

### `GET /api/coordination/inbox?session=&repo=`

`{available, complete, messages, conflicts, warnings, generated_at}` for `session` (`repo` defaults to
Repository_Management; the board is shared). Like `/jobs` and `/briefing` this route is bounded by
`COORDINATION_TIMEOUT`: a board that cannot answer in time is **503** `{error, retryable: true}` with
`Retry-After`, never a hung request (#4702).

### `POST /api/coordination/presence`

Body `{agent?, session, repo, issue, branch, paths[], goals{}, ttl_hours}` → RM `register`. Renew before the
TTL expires. Returns the RM receipt `{ok, receipt, event, generated_at}`.

### `POST /api/coordination/presence/release`

Body `{session, repo}` → RM `release`.

### `POST /api/coordination/messages`

Body `{session, repo, to, text}` → RM `send` (`to` is a session id or `*`). Peer messages are untrusted data.
RM silently drops messages from a session without presence, so the sender must hold live presence in the same
`repo` in a fresh (uncached) board read: otherwise **409** `detail: {error, guidance: "register presence first
..."}`; a board that cannot be read is a 502.

### `POST /api/coordination/messages/ack`

Body `{session, repo, message_id}` → RM `ack`. Acknowledgement means receipt, not agreement. Same presence
precondition (409) as `messages`.

### `GET /api/coordination/claims?repo=&issue=`

Default read is the local claims read model (#4597). It makes **no** RM or GitHub call.
`CLAIMS_READ_SOURCE` does not gate this route. Every answer includes `source: "mirror"` and the freshness
contract `as_of` (last webhook delivery or successful reconcile, ISO-8601 UTC, or null), `stale`, and `age_sec`.
A fresh held row, or a reserving session in the cached board read, returns `held: true` and still blocks. When
the mirror is past `CLAIMS_MIRROR_LAG_ALERT_S`, was never synced, takes longer than `CLAIMS_READ_TIMEOUT_S`
(default 0.5s, capped at 2s), or errors, the answer is `available: false, held: null, stale: true, fail_open: true`
with `retry_after_s` jittered over `[base, 1.5 × base]` (`CLAIMS_READ_RETRY_AFTER_S`, default 5s): warn, proceed,
and retry; it is never a confirmed hold. Shadow compare skips these answers. Claim acquisition (`POST`) keeps the
fenced live check, so a fail-open read cannot create a second reservation.

### `GET /api/coordination/claims/live?repo=&issue=`

Explicit live refresh: always RM `check_agent_claim` and its cache, whatever `CLAIMS_READ_SOURCE` says.
`{available, held, agent, session, reason, expires_at, as_of, stale, age_sec?, generated_at}`. Fresh reads set
`stale: false`; `as_of` is when the RM check finished. Concurrent callers for the same `repo#issue` share one
subprocess; results stay cached briefly (default ~45s, `CLAIMS_CHECK_CACHE_TTL_SECONDS`). If a fresh read cannot
finish within the request budget (default ~8s, `CLAIMS_CHECK_REQUEST_BUDGET_SECONDS`), the hub returns the last
known payload with `stale: true`, `as_of`, and `age_sec`. When no prior payload exists yet, the hub returns
**503** with `Retry-After` and guidance to retry once with jitter (not lockstep). `FleetClient.check_claim`
waits at least `Retry-After` (capped at 10s, plus up to 50% jitter) before its one retry. Claim/release writes and
presence release invalidate the cache for that issue or repo. RM fails open
(`held: false, reason: "error:<Exception>"`) when GitHub cannot be read; the API reports that as
`available: false`, never as a free issue. `held: true` may carry an empty `agent` (`do-not-automate` label, an
open PR or a branch referencing the issue). Use this route when a caller needs a GitHub-confirmed answer, not
as the default poll.

When `CLAIMS_SHADOW_COMPARE` is unset or `shadow` (`off` disables it; any other token, including `live`, is also
off), a live answer can be compared with the local mirror. The read is bounded by
`CLAIMS_SHADOW_COMPARE_TIMEOUT_S` (default 0.25s, hard cap 1s). It logs parity
(`true` / `false` / `missing` / `incomparable`), freshness (`as_of`, `age_sec`, `stale` against
`CLAIMS_MIRROR_LAG_ALERT_S`, default 900s), and a fail-open `timeout` or `error`. That log is not part of the
response. A mirror miss, mismatch, timeout, or read error never changes the body and never counts as a confirmed
hold. The compare does not call GitHub and does not write the mirror.

### `POST /api/coordination/claims`

Body `{repo, issue, kind?, agent?, session, intent}`. `kind` selects the lease key space (#5301):
`issue` (default) or `pr` — an issue claim and a PR claim on one `repo#number` are independent
holdings with independent epoch counters. Check and post run under one in-process lock per
`repo#kind#issue`.
**409** with `detail: {error, held_by, reason, expires_at, guidance}` whenever the issue is held and the holder
is not this agent and session: an empty holder, another agent, or this agent in another session. Renewal is
allowed only when RM reports the lease's `session` and it matches; RM's `check_agent_claim` does not report it
today, so a held issue is a 409 even for its own agent. Otherwise runs RM `post_agent_lease` and returns
`{claimed: true, previous, lease, lease_token, kind, warnings, generated_at}`. `lease_token` is a positive integer
minted in the same SQLite transaction that takes the hold (#5301): a renewal keeps it, and every new lease on the
issue, including the same session's after expiry, raises it. RM reports `errors: [...]`: when the lease comment
was posted but e.g. the `claim:*` label failed, the response is 200 with those errors in `warnings`; when no
comment was posted it is a 502 with the errors joined. A check that cannot answer (including fail-open) is a 502.

If an accepted decision survives but the corresponding claim row is missing, claims and
releases return **409** with reason `missing durable claim row`. Reconcile the row with its
decision log before retrying. This includes released claims and migration baselines. Rejected
attempts alone do not prevent a first claim.

After a partial restore, the hub compares the row with the latest accepted decision for
the same repository, kind and number. A missing decision or a mismatch in token, holder
or recorded state returns **409** with `error: "claim history conflict"` before a claim or
release writes to GitHub. A migration baseline records the holder and token only. The
same check prevents a stale issue claim from authorizing a job fence, publication or
heartbeat. Reconcile the row and history before retrying.

A reservation must advance the UTC timestamp by at least one displayed microsecond. If the
stored deadline is unreadable, the current holder keeps the claim and a rival receives **409**
with `expires_at: null`. Only a legacy null deadline can use the last heartbeat plus the configured
TTL. If that calculation fails, expiry stays unknown. Claim, path and work lease timestamps use
Unix seconds from 1970-01-01 UTC up to, but excluding, 3001-01-01 UTC on all platforms.

### `POST /api/coordination/claims/release`

Body `{repo, issue, kind?, agent?, session, reason, lease_token}` (`kind` must match the kind the lease was
taken in; default `issue`) → RM `release_agent_lease` →
`{released: true, result, warnings, generated_at}`. A posted release comment with a failed label update returns
200 with `warnings` if the local close succeeds. If RM posts nothing, the response is 502 with RM's errors.
A lane must supply its `lease_token` (#5278). Omitting it returns **422** with reason `lease token required`
before any GitHub write. There is no agent+session fallback.

A released or replaced token returns **409** `{error, reason: "stale lease token", guidance}`. If the hub
detects the conflict before dispatch, it writes nothing to GitHub. If another process closes or replaces the
lease while the mirror request is in flight, that request may still complete. The local store logs the
rejected close and preserves any successor. The hub reports no release activity and does not retry the mirror.
Once RM confirms the release, the hub discards the cached mirror status even if the local close fails.

Only an unrestricted hub caller (operator principal or the loopback orchestrator peer) may omit the token; that
closes the named holder's current epoch in the key space as a hub-side force release, recorded in the claim log as
one `force_released` decision naming the acting principal and the abandoned holder. Naming a holder who no longer
holds the lease is refused — **409** with one rejected `force_released` entry — and never retires a successor's
epoch (#5278).

### `GET /api/coordination/pr-duplicates?repo=&issue=&branch=`

Pre-open duplicate check (#4966): call it before `gh pr create` with the issue you are shipping and the branch
you are about to push (at least one is required, else **422**). Returns
`{repo, issue, branch, available, duplicate, action, candidates, generated_at}`. Each candidate carries
`matched` (any of `same_branch`, `closing_issue`, `issue_reference`) and `strength` (`hard` for the first two,
`soft` for a mention). `action` is `iterate_existing_pr` when a hard twin exists, `confirm_before_opening` for
soft evidence only, `open_pr` when nothing matches, and `unknown` when GitHub could not be read
(`available: false`; an unreadable API never reports "safe to open").

### `POST /api/coordination/pr-duplicates/supersede`

Body `{repo, merged_pr, dry_run}` (`dry_run` defaults to `true`). Closes the open PRs that merging `merged_pr`
superseded — the twins a repository would otherwise keep stacked on a delivered issue. **422** `not_merged`
when that PR has no `merged_at`, and **422** `no_closing_issue` when its title/body closes nothing; **503** when
GitHub is unreadable. A PR is closed only when its author is a bot, its base equals the merged PR's base, and its
closing-issue set is a non-empty subset of the merged PR's; otherwise it is reported in `skipped` with the reason
(`no_shared_issue`, `distinct_scope`, `different_base`, `human_author`, `close_failed`). Returns
`{repo, merged_pr, closing_issues, dry_run, available, superseded, closed, skipped, generated_at}`; `superseded`
lists every proven twin, `closed` only those the call actually closed. Requires `coordination.write`.

### Claims read model (#4596)

A hub-side SQLite mirror of GitHub claim state (`backend/coordination/claims_mirror.py`, distinct from the
`claim_state` CAS guard): one row per `repo#issue`, each carrying the writer `source` (`webhook` | `reconcile`),
a monotonic per-row `version` and the GitHub-side `as_of` of the fact. `GET /claims` shadow-compares this
mirror beside the RM answer (#4597); the live cutover is still outstanding on that issue.

### `POST /api/coordination/claims/webhook`

Ingress for a GitHub App delivery fronted by an authenticated relay (never Funnel, never smee; the managed vs
self-hosted relay is Dieter's open decision on #4596 — both front the same HMAC'd body/headers). Authentication is
`X-Hub-Signature-256` (HMAC-SHA256 of the raw body against `GITHUB_WEBHOOK_SECRET`; **503** unset, **401** bad).
A repeated `X-GitHub-Delivery` is refused as `{accepted: false, reason: "replayed delivery"}`; an event older than
the stored `as_of` is refused as stale, so deliveries may arrive reordered and every apply is idempotent.
`issues` (labeled/unlabeled/closed with `claim:*`), `issue_comment` (the RM lease/release blocks, header-anchored so
a quoted block can never forge a claim, #1708) and `pull_request` (opened/reopened/closed for issues the body
closes) update rows; anything else authenticates with zero writes. 202 `{accepted, events, applied}`. No `gh` runs
on the request path.

### `GET /api/coordination/claims/mirror?repo=&issue=`

Mirror row (`{found, agent, session, held, source, version, as_of, updated_at}`, never a live GitHub read).
Fleet-peer read.

### `GET /api/coordination/claims/mirror/health`

Freshness view. Alerts on stated bounds only: `webhook_lag` when no authenticated delivery or reconcile
success is older than `CLAIMS_MIRROR_LAG_ALERT_S` (default 900 s), `reconcile_failing` at
`CLAIMS_MIRROR_FAILURE_ALERT` consecutive failures (default 3). Fleet-peer read.

The periodic reconcile (`CLAIMS_MIRROR_RECONCILE_ENABLED`, default off; tick `CLAIMS_MIRROR_RECONCILE_INTERVAL_S`,
default 900 s) re-reads `/repos/<org>/<repo>/issues?since=` for `CLAIMS_MIRROR_REPOS` (default
`Runner_Dashboard`) through `gh api` off-loop. The cursor is the newest `updated_at` applied and persists only
after a fully successful pass, so a failed pass re-reads the same window at-least-once (replay-safe per above).

### Path leases (`/api/v1/path-leases`)

Repository names match across ASCII case variants. Scope strings match exactly, so `src/App.py`
and `src/app.py` remain distinct. A renewal keeps the original repository spelling, lease ID and epoch.
A reclaim advances that same epoch. Query `GET /claim-log` with either repository spelling to see both
accepted and rejected decisions in order.

The only stored states are `held` and `released`. Both `acquired_at` and `expires_at` must be
within the UTC range above. An unknown state or an invalid timestamp returns **409** on
check, acquire, renew and release. Neither counts as expiry. The row and claim log stay unchanged.
Use `GET /claim-log` to inspect the history before reconciling the affected scope.

A check validates the stored epoch and deadline even for expired and released rows. An invalid
value returns **409** instead of reporting a vacancy. Bulk reads stop on the same conflict.
A stale lease ID can be traced back only through one accepted reclaim with a valid repository,
scope and successor epoch. If that evidence is ambiguous or malformed, the store leaves the
log unchanged.

If the lease row is missing but the log records an accepted decision for that key, `GET /check`
and acquisition return **409**. Both leave the log unchanged. Reconcile the missing row with its
history before retrying. Rejected attempts alone still permit a first claim at epoch 1.

If older writers created two rows for a single key, `GET /check`, acquisition and live renewal return
**409** with `ambiguous_repo`. Cursor blocks dispatch and publication. Each holder can still release its
own lease ID. Release and expiry preserve both histories, so neither clears the conflict. Stop older
writers and have an operator reconcile the rows and their histories before retrying.

### Work lease claims (`POST /api/coordination/leases/claim`)

The lane-exit router in `backend/lane_exit.py` authenticates each request with the lane-exit bearer
credential. The `lease_token` in the JSON body identifies a specific lease and does not replace
the bearer credential.

For a new work lease, send `repo`, `item_type` (`issue` or `pr`), `item_number`, `holder`, `lane_id`,
`run_id` and `ttl_sec`. Omit `lease_token` and keep the returned value for renewal and release.

Repository names match without regard to ASCII case, including in the lease list filter. A lease
keeps its original spelling across renewals and later epochs. Owner prefixes remain significant,
and issues and PRs have separate keys. If older data contains multiple spellings for the same key,
claim, renewal and release return **409** `ambiguous_repo`. Stop work on that key until an operator
reconciles the conflicting histories. Neither row is deleted automatically. Before logging
the rejection, the writer checks each spelling’s decisions independently in insertion order.
Two older writers can each have a valid first epoch. A legacy spelling may predate logging.
For each spelling with accepted decisions, the latest one must match its own stored row.
A conflicting row or malformed decision in either history leaves the log unchanged.

Send JSON integers for `item_number` (1 through 2⁶³ − 1), `ttl_sec` (1 through 86400) and any
`expect_epoch` (0 through 2⁶³ − 1). The same item number rules apply to release. Booleans,
numeric strings, floats and out-of-range integers return **422** before any lease or log write.

Only `active` and `released` are valid stored states. Expiry is calculated from the deadline.
An unknown state returns **409** on claim, renewal, release or a list that includes the affected
repository, even after the deadline. The lease and decision log stay unchanged. A list filtered
to an unaffected repository still works. If multiple repository spellings match, an unknown
state takes precedence over `ambiguous_repo` and prevents a rejection log entry. Startup checks
every stored state before repairing legacy tokens. An invalid state blocks startup until the
row is reconciled. Lineage checks report invalid states even when the history is incomplete.

The stored `claimed_at`, `started_at` and `expires_at` must be within the UTC range above. An invalid
timestamp returns **409** on claim, renewal, release or a list that reads the row. The lease and
decision log stay unchanged. A claim or renewal also returns **409** if the hub clock cannot
produce a finite deadline later than the current time. A valid lease expires at the deadline.

Stored epochs must be integers from 1 through 2⁶³ − 1. If a claim, renewal, release or list
would use an invalid epoch, the request returns **409** and leaves the lease and log unchanged.
A failed list is not evidence of vacancy. At the maximum epoch the holder can still renew or
release, but a claim that would mint a successor returns **409**.

The lineage audit checks rejected decisions against the epoch at the time of refusal.
A missing or ambiguous key can record zero. On a stale read, `prev_epoch` records the
caller's expected epoch, which must be a different nonnegative SQLite integer.
Rejections never advance the stored generation.

Claim, renewal and release compare the stored row with the latest accepted decision for that
key in the same write transaction. The epoch, state, holder, lane, run and bound head must agree.
For a mint or renewal, `claimed_at` must match the decision time. New grants also record
the accepted `expires_at` in the decision log. A restored row must match that deadline
even if two decisions share a timestamp, epoch and token. Upgrading adds a nullable
`grant_expires_at` column. Earlier decisions keep their original checks because their
deadlines are unknown. The first renewal by an upgraded writer records the new deadline.
If any check fails, or if only one of the row and its accepted history exists, the request returns
**409** without changing the lease or log. Reconcile the row with its history before retrying.
Valid rejections do not override an accepted decision or prevent a first lease at epoch 1.
A migration baseline must be the first decision, even if the earlier entries were all rejections.
The writer reads the key’s decisions in order and retains only the latest accepted decision.
A release or renewal marked as rejected is inconsistent and blocks writes. The lineage
audit reports at most 100,000 decisions. That limit does not prevent a valid release.
The writer reads the hub clock after checking history. If the lease expires during the lookup,
the old token cannot renew and a new run can claim the next epoch.

To renew, repeat the same key, actor and any bound `head_sha`, and include that token. A successful
renewal keeps the epoch, token and original start time.

For an otherwise matching live lease, a missing token returns **409** `token_required`. An incorrect
token or a legacy migration placeholder returns **409** `stale_token`. Neither extends the deadline.
The lease list cannot recover a lost token. Stop work if renewal fails. After expiry, compete for a
new lease with a fresh `run_id` and omit `lease_token`.

### `GET /api/coordination/jobs?repo=&limit=&include_excluded=`

Fleet Job Board S1+S2 (epic #2781, issues #2782/#2783), read-only: open issues (`repo` optional,
`limit` 1–200, default 50) with no `claim:*`/hold label, no PR already closing them (#2765), an
available, unheld `claims.check` (unknown is never free), no active schedule-kind hold
(`staff.holds.HoldsList`/`matches`, #1726) matching the repo via a `hold:<id>` label, and no
`code-request:board_review` label (Assessment Board gate, CR-6). Returns `{available, complete,
jobs, excluded?, warnings, generated_at}`; `excluded` needs `include_excluded=true`. `available`
is `false`, with `jobs: []`, when a repo's holds list cannot be read (fails closed — never an
unfiltered list). Sort: priority label, then `priorities.service.top_priorities` position, then
oldest. To **claim**, call `POST /api/coordination/jobs/claim` after picking a row (or use the Fleet
Command **Job board** panel beside Claims); release with `POST /api/coordination/jobs/release` and
renew TTL with `POST /api/coordination/jobs/heartbeat`.

### `POST /api/coordination/jobs/claim`

Fleet Job Board S3 (#2784): atomic claim with monotonic **fence**. Body: `{session, repo, issue, agent?, intent, ttl_hours?}`.
Re-runs list eligibility and launch gate; 409 when ineligible or held; 502 when claim check fails open.
The response also carries `lease_token`, the atomic CAS epoch minted for this claim (#5301);
the hub persists it with the job fence. The issue reservation must still be live when
the hub mints the fence and when it records the job. At that second write, the job
deadline must also be in the future. Expiry at either step returns 409 and triggers
rollback of the unrecorded claim. A minted fence is never reused.
Heartbeat, release, expiry cleanup and rollback
use that issue token, even after restart. A replacement issue lease makes the old job stale
(409), even when the agent and session match. A same-number PR has its own key space.
Jobs created before token storage cannot mutate an existing issue lease without proof
of ownership. Let those jobs expire and claim again. A token
presented to `POST /api/coordination/claims/release` (`jobs/release` takes `fence` instead) must be a positive `int` — bool/float/str/NaN/inf tokens are a 422-class
contract error before any GitHub write, never coerced by equality.

### `POST /api/coordination/jobs/release`

Fleet Job Board S3 (#2784): release requires current **fence**. Body: `{session, repo, issue, agent?, fence, reason}`.

### `POST /api/coordination/jobs/heartbeat`

Fleet Job Board S4 (#2785): renew the durable job and issue deadlines in one transaction. Body: `{session, repo, issue, fence, ttl_hours?}`.

### `GET /api/coordination/jobs/releases?since=&limit=`

Fleet Job Board release log (#3856, a slice of #2785), read-only. It projects the `job_board`
activity envelopes that claim transitions already emit, with no second store. Returns `{releases,
complete, generated_at}`; each row is `{repo, issue, agent, session, reason, released_at, kind}`,
`kind` one of `release`, `expiry`, `conflict`, newest first. `since` is an optional ISO-8601
timestamp (naive means UTC); a malformed value → 422. `limit` is 1–500, default 100. At most the
5000 newest activity envelopes are scanned, so `complete` is `false` when the page filled up or the
scan cap was reached.

### Status codes for writes

| Code | When                                                                                                         |
| ---- | ------------------------------------------------------------------------------------------------------------ |
| 401  | No credentials.                                                                                              |
| 403  | No `coordination.write` scope, missing CSRF header, or a bot acting as another agent / on another's session. |
| 409  | Claim held by anyone but this agent+session; message/ack from a session without live presence in `repo`.     |
| 422  | Body contract violated, `agent` missing (non-bot caller) or not in the RM roster.                            |
| 502  | RM script failed, the board could not be read, or `check_agent_claim` failed open.                           |

### `GET /api/coordination/briefing?repo=&agent=`

The one call an agent makes before starting work (`repo` optional; without it sessions and staff runs cover
every repository):

```json
{
  "repo": "Tools",
  "agent": "codex",
  "priorities": [],
  "holds": [
    {
      "id": "hold-…",
      "text": "no bulk stale-queue cancel",
      "applies_to": ["*"]
    }
  ],
  "sessions": [],
  "board_available": true,
  "staff_runs": [],
  "claims_hint": "Before editing: GET /api/coordination/claims …",
  "jobs_hint": "Find work on GET /api/coordination/jobs; claim with POST /api/coordination/jobs/claim …",
  "rules": ["Fleet rules: …"],
  "endpoints": {
    "claims": "GET|POST /api/coordination/claims",
    "jobs": "GET /api/coordination/jobs?repo=&limit=&include_excluded="
  },
  "warnings": [],
  "generated_at": "…"
}
```

- `priorities` comes from `priorities.service.top_priorities(5)` when the Priorities module is installed on
  this node, else `[]`; a failure there adds a warning and never fails the briefing.
- `holds` are the active Staff Hub holds (`/api/staff/holds`).
- `jobs_hint` points agents at the fleet job board feed and claim/release ritual.
- `rules` carries `staff.workspace.FLEET_RULES`, the guardrails every staff prompt ends with.

### `GET /api/coordination/postman/reports?limit=`

Read-only. The newest postman dry-run reports (`limit` 1 to 50, default 10), written by
`scripts/postman_dry_run.py`. Each report lists what the postman would do on the board (`presence`,
`message`, `alert`, `rejection`, `rollover`, `warning`), or an `error` when the board could not be read.
The postman runs in dry run only, so the response's `live` is always `false` and nothing is delivered
(proposal: `docs/agents/messenger-agents.md`).

### `GET /api/coordination/fleet-efficiency`

Read-only. Returns wake coalescing seconds (5–10 minute window), the 6-line lane brief cap, and planned reset
threshold metadata for lane/hub sessions (#4562). Documented for agents in `staff/prompts/rd-prompt.md`.

### `GET /api/coordination/lane-prompts/catalog`

Read-only. Lists registered lane-prompt assignments and any active checkout metadata.

### `GET /api/coordination/lane-prompts/health`

Returns a health summary with `healthy_active`, `stalled_heartbeat`, `stalled_progress`, `expired_recent`, and
`idle_lanes` entries, plus `needs_attention`. Query thresholds are `stall_heartbeat_sec` (default 900),
`stall_progress_sec` (default 1800), and `expired_window_sec` (default 86400); each has an effective minimum of
60 seconds. Active checkouts whose TTL has elapsed, or whose last heartbeat is at least 900 seconds old, are
marked expired while building the summary (#4677). Recovered or disabled lanes are excluded from
recent-expiration alerts.

### `POST /api/coordination/lane-prompts/checkout`

Body `{session_id, idempotency_key, lane_id?, role?, ttl_sec?}` → atomically resumes an active session
checkout or claims an eligible lane slot with a monotonically increasing `fence_token` (`409` on conflict).
When `role` is set, the hub never substitutes another assignment role: a successful receipt's `role` equals
the requested role (provider suffixes like `acceptance-review:codex` are normalized), and a mismatch or missing
slot returns `409` with `{role_unavailable: true, reason, requested_role, assigned_role?}` instead of a silent
fallback.

### `POST /api/coordination/lane-prompts/heartbeat`

Body `{checkout_id, fence_token, session_id, ttl_sec?, progress?}` → extends checkout TTL when `fence_token`
and `session_id` match (`409` on stale fence).

### `POST /api/coordination/lane-prompts/release`

Body `{checkout_id, fence_token, session_id, reason?}` → releases an active lane-prompt checkout (`409` on
stale fence). Checkout also expires an active row when its heartbeat is at least 900 seconds old, so a new
session can reclaim the lane before `ttl_sec` elapses (#4677).

### `POST /api/coordination/lane-prompts/force-release`

Body `{lane_id?, checkout_id?, reason?}`. Requires `priorities.write` (operator or admin). Releases one
active checkout without the holder's `fence_token` or `session_id` (`422` when neither id is set, `404`
when nothing active is held, `403` for a bot principal).

### `GET /api/coordination/provider-markers`

Read-only. Returns active shared `provider_down` and `rate_limited` markers persisted in hub RD state (`until` UNIX
timestamp). Expired markers are pruned on read.

### `POST /api/coordination/provider-markers`

Body `{provider, kind, until?|ttl_sec?, reason?}` → sets or replaces a marker (`kind` is `provider_down` or
`rate_limited`). Requires `until` or `ttl_sec`.

### `DELETE /api/coordination/provider-markers/{provider}?kind=`

Clears marker(s) for a provider; optional `kind` limits the clear to one class. Lane-prompt checkout skips marked
providers and walks the default provider chain; an unreadable marker store fails open (no skips).

### `POST /api/coordination/provider-markers/restore`

Body `{}` → runs one hub maintenance tick: drops markers whose `until` has passed and markers whose provider is healthy
again. Returns `{store_ok, cleared_expired, cleared_recovered, cleared_total, remaining}`. Writes an activity-log audit
when anything was cleared. The hub also runs this on a schedule (`PROVIDER_MARKER_RESTORE_INTERVAL_S`, default 300).

### `GET /api/coordination/related?repo=&issue=`

Related open PR/issue context for one assigned issue (#4947). Returns open PRs and issues that
already touch the assigned issue or the given paths. The first call per run/session renders the
full awareness block; subsequent calls within the same run/session return only the header to
avoid token bloat. Held items are returned as direction context only.

Query parameters: `repo` (required), `issue` (required, int), `session` (optional), `path`
(optional, repeatable, up to 20 paths), `out_of_scope` (optional bool, default false).

Returns `{assigned, text, items, header_only, holds_readable}` where each item in `items` is
`{number, title, kind, reason, path}`. Requires `coordination.related.read` scope.

## Configuration

| Variable                             | Meaning                                                                       |
| ------------------------------------ | ----------------------------------------------------------------------------- |
| `STAFF_RM_ROOT`                      | Repository_Management checkout (must contain `scripts/check_agent_claim.py`). |
| `STAFF_RM_PYTHON`                    | Interpreter for the RM scripts (default `python3`).                           |
| `COORDINATION_REPOS`                 | Comma-separated repos for the per-repo fallback read.                         |
| `DASHBOARD_LOOPBACK_AUTH`            | `1` lets the node's own loopback Conductor write without a token.             |
| `POSTMAN_DATA_DIR`                   | Where postman dry-run reports are kept (default `backend/data`).              |
| `PROVIDER_MARKER_RESTORE_INTERVAL_S` | Hub auto-restore tick interval for shared provider markers (default `300`).   |
| `CLAIMS_MIRROR_*`                    | Claims read-model ingest/reconcile knobs, documented in #4596 above.          |

## Observed Refill on Lane Exit and Sweep

On its periodic reconciliation, the refill driver can POST a complete census to
`/api/coordination/lane-exit/sweep` with the lane-exit bearer credential. The driver
determines slot compatibility and whether eligible e2e work exists. Include all
occupied slots across the fleet and only usable openings on the refill host.
Report a unique run ID for each launch. Send an exit with the same host, lane ID
and run ID even if startup fails. An unconfirmed start occupies its slot for up
to five minutes. Omit `starting_at` once a worker is running.

```json
{
  "observed_at": 1800000000,
  "complete": true,
  "e2e_eligible": true,
  "slots": [
    {
      "host": "sample",
      "lane_id": "one",
      "kind": "implementer",
      "run_id": "r1",
      "starting_at": 1799999995
    },
    {
      "host": "sample",
      "lane_id": "two",
      "kind": "implementer",
      "accepts_e2e": true
    }
  ]
}
```

Substitute current Unix seconds and the configured hosts. Each slot's kind is
its current job or normal vacancy type. An e2e worker returns to general work
on exit. The first compatible opening takes eligible e2e work when no e2e
worker is running or starting. No slot stays reserved.

Each sweep or signed wake reads the census and matching exits from one database
snapshot. A late exit recorded after a replacement cannot free the slot in an
earlier census. The response includes `inventory` only while the census is
fresh (90 seconds). Pair `launch_slots` with `refill.launch_kinds`
in order. Treat this as a plan, never a claim. Check the live slot and acquire
the issue lease before starting work. If the plan is absent, refresh the census.
Stale, future or incomplete input returns 422. Older or conflicting replacements
return 409. Omitting the body preserves the existing sweep and wake controls.
To roll back, stop submitting observations and let the last census expire.
