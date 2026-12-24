# Staff Hub

> Operator and agent playbook: [Operating the Fleet Through the Dashboard](operating-the-fleet-through-the-dashboard.md).

Epic [#1192](https://github.com/D-sorganization/Runner_Dashboard/issues/1192).
The Staff Hub runs named AI "staff" roles (Night Watch, Issue Remediator,
Project Steward, …) as local CLI subprocesses on a dashboard node, records
every run, and streams the output to the operator console.

## Contract

| Concern                                                                     | Owner                                                           | Mechanism                                                                                                           |
| --------------------------------------------------------------------------- | --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| Role definitions (`staff/roles/*.yml`) and playbooks (`docs/fleet-*.md`)    | Repository_Management                                           | Read by path (`STAFF_ROLES_DIR`, or the sibling checkout); never imported                                           |
| Lease ritual (`check_agent_claim`, `post_agent_lease`, `agent_communicate`) | Repository_Management                                           | Subprocess from `STAFF_RM_ROOT` or the sibling checkout                                                             |
| Run store, scheduler, board, stream, API                                    | Runner Dashboard (`backend/staff/`, `backend/routers/staff.py`) | Node-local SQLite `staff_runs.sqlite3` under the config dir                                                         |
| Provider CLIs                                                               | The node                                                        | `claude`, `codex`, `agy`, `gemini`, `cursor-agent`, `grok` on `PATH`; an Ollama server for `ollama`/`claude-ollama` |

On hub-a-class nodes the dashboard service runs in **WSL** while provider CLIs are often
installed on Windows. Symlink `~/.local/bin/agy` to the WinGet `agy.exe` (see
`docs/operations/node-a-staff-worker.md`). Staff dispatch executes `agy` from WSL `PATH`; a
missing binary is classified `cli_missing`, an expired Google session `auth_expired` (run
`agy` in WSL (select Google OAuth) and complete the browser flow).

## API (`/api/staff`)

| Method | Path                             | Auth                      | Purpose                                                                                                                                                                                                   |
| ------ | -------------------------------- | ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| GET    | `/api/staff/roster`              | fleet peer                | Roster: roles, provider availability, active counts                                                                                                                                                       |
| GET    | `/api/staff/board`               | fleet peer                | Status monitor. Fleet-wide when peers are configured (`machines`, `online`, `offline`, merged `running`/`queued`/spend, `liveness_alerts`); `?local=1` returns this node only (with its `liveness` list)  |
| GET    | `/api/staff/summary`             | fleet peer                | One-call brief for Barb/Orchestrator: `in_flight`, `attention` (failed/blocked 24 h), `recent_24h`, `spend_today_usd`, `providers` per machine, `providers_cooldown`, `holds`, `liveness_alerts`, `roles` |
| GET    | `/api/staff/runs`                | fleet peer                | History; filters `role`, `status`, `since`, `limit`                                                                                                                                                       |
| GET    | `/api/staff/runs/{id}`           | fleet peer                | One run plus its events                                                                                                                                                                                   |
| GET    | `/api/staff/runs/{id}/stream`    | fleet peer                | Server-sent events until the run ends                                                                                                                                                                     |
| POST   | `/api/staff/{role}/run`          | bearer (`staff.dispatch`) | Dispatch; `dry_run: true` returns the plan only; loopback without a bearer is rejected (#2053)                                                                                                            |
| POST   | `/api/staff/{role}/self-test`    | bearer (`staff.dispatch`) | Dry-run dispatch plan for one role; optional `persona_drill=true` runs the isolated #3704 fallback drill (#3852)                                                                                          |
| POST   | `/api/staff/self-test/desk-core` | bearer (`staff.dispatch`) | Same check for the seven Desk core roles (`STAFF_DESK_CORE_ROLES` override); aggregated per-role results (#3852)                                                                                          |
| POST   | `/api/staff/runs/{id}/cancel`    | orchestrator peer         | Terminate a run                                                                                                                                                                                           |
| GET    | `/api/staff/schedule`            | fleet peer                | Per role: next fire, in window now, blocking hold, budget, last fired                                                                                                                                     |
| GET    | `/api/staff/holds`               | fleet peer                | The holds list                                                                                                                                                                                            |
| PUT    | `/api/staff/holds`               | orchestrator peer         | Replace the holds list                                                                                                                                                                                    |
| GET    | `/api/staff/exclusions`          | fleet peer                | Dispatch exclusions (repo/issue lanes), each flagged `active`                                                                                                                                             |
| POST   | `/api/staff/exclusions`          | orchestrator peer         | Add an exclusion; `repo`, `owner`, `reason` required; optional `issue`, `path_glob`, `expires_at`                                                                                                         |
| DELETE | `/api/staff/exclusions/{id}`     | orchestrator peer         | Lift an exclusion                                                                                                                                                                                         |
| GET    | `/api/staff/usage`               | fleet peer                | Cost and token usage grouped by `provider`, `role` or `day` (`?group=`, `?since=`), with totals and the daily budget percent                                                                              |
| GET    | `/api/staff/usage/pricing`       | fleet peer                | The price table used for estimates                                                                                                                                                                        |
| POST   | `/api/staff/usage/export`        | orchestrator peer         | Append today's per-provider totals to Repository_Management `data/credit_usage.json` via `scripts/append_credit_usage.py` (503 without an RM checkout)                                                    |
| GET    | `/api/staff/quota`               | fleet peer                | Billing kind and live plan windows per provider (#1587); local files only                                                                                                                                 |

Fleet hub only (hub-a):

| Method | Path                   | Auth                        | Purpose                                                                      |
| ------ | ---------------------- | --------------------------- | ---------------------------------------------------------------------------- |
| POST   | `/api/fleet/run-token` | `HUB_FLEET_TOKEN` + node id | Mint a GitHub App installation token for a staff run on a spoke node (#2051) |

POST bodies need the CSRF sentinel header `X-Requested-With: XMLHttpRequest`
like every other dashboard POST. Dispatch (`POST /api/staff/{role}/run`) requires
`Authorization: Bearer …` with a principal that holds `staff.dispatch` (operator
or bot service token, or `HUB_FLEET_TOKEN`). Loopback development auth does not
substitute for a bearer on dispatch, including `dry_run` previews (#2053). Other
staff mutations document their scope on the table above.

Example dispatch:

```bash
curl -s -X POST http://127.0.0.1:8321/api/staff/night-watch/run \
  -H 'Authorization: Bearer $HUB_FLEET_TOKEN' -H 'X-Requested-With: XMLHttpRequest' \
  -H 'Content-Type: application/json' \
  -d '{"repo": "UpstreamDrift", "issue": 10622, "provider": "claude"}'
```

Optional dispatch body fields for unattended skill injection (#2157):

| Field             | Purpose                                                                                                                                                                                                                            |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `task_type`       | Narrows the skills registry match (for example `staff-dispatch`, `open-pr`). Omit to match any task type declared on the skill.                                                                                                    |
| `skill`           | Explicit skill package name (`SKILL.md` `name:`). When set, the name must exist or dispatch returns 422; when omitted, the hub matches `role` + `repo` + `task_type` and falls back to `fleet-staff-unattended` or standards-only. |
| `standards_extra` | Additional standards text appended to the fleet standards block for this run only.                                                                                                                                                 |

## Machine targeting

`machine` in the dispatch body is `local` (default; also this host's own
name), a peer name from `FLEET_NODES` or the machine registry (case
insensitive), or `auto`. `auto` fetches every peer's local board and picks the
online node with the fewest active runs that has the provider installed, ties
going to the local node; if no peer answers the run stays local. A dispatch
aimed at a peer is forwarded to that node's `/api/staff/{role}/run` with the
`HUB_FLEET_TOKEN` bearer and returns the node's answer plus `forwarded_to`.
An unreachable peer is a 503; a peer that rejects the request passes its
status and detail through. Unknown names are a 422 listing the known machines.

## Run lifecycle

`queued → preparing → running → succeeded | failed | cancelled`, or
`blocked` when `check_agent_claim` reports the issue is held by another agent,
or when the atomic tokened issue lease is already held by another lane (#5301):
admission mints a CAS epoch in the typed `issue` key space before posting the
lease comment, the minted epoch is stored on the run (`lease_token`), and the
exit release is fenced by it so a stale run can never retire a replacement
lease.
`preparing` creates a git worktree under `STAFF_WORKTREES_ROOT`
(default `<repos root>/_staff_worktrees`) from `origin/main` on a
`staff/<role>-<target>-<id>` branch, cloning the repository bloblessly when no
local checkout exists. The prompt is the role instructions, the playbook path,
the target, and the fixed fleet rules (worktree only, TDD, draft PR, no merge).

## Scheduling, holds and budgets (#1196)

`backend/staff/scheduler.py` runs an in-process ticker (default every 30 s,
started from server startup next to the other background loops, gated by
`STAFF_SCHEDULER_ENABLED`). For each dispatchable role with a `schedule`
(five-field cron, `America/Los_Angeles`, parsed by `staff/schedule.py` with
no third-party dependency) it computes the next slot after the role's cursor
and, once that slot has passed, submits `RunRequest(role, repo=<first repo>,
prompt="Scheduled run", requested_by="scheduler")` when every gate opens:

1. **Window** — `window: {start, end}` in role YAML, wall clock in LA; `start >
end` is overnight (`22:00`–`06:00`), start inclusive, end exclusive, empty
   means always open.
2. **Holds** — no active hold in the holds list matches the role (`applies_to`
   contains the role name, `*`, or `repo:<name>` for the role's first repo).
3. **One run per role** — no queued/preparing/running run for the role.
4. **Budget** — `staff/budget.py` compares today's spend for the role (local
   midnight, `RunStore.spend_by_role_since`) with `budget.usd_per_day`; a run
   is refused when the cap is reached or when `usd_per_run` would push past
   it. Alerts log at 75 %, 90 % and 100 % of the cap, once per threshold per
   role with a six-hour debounce (in memory).

A handled slot moves the role's cursor to _now_ whether it fired or was
skipped, so a node that was asleep fires at most once when it wakes and a slot
skipped for a hold is not retried until the next slot. Cursor, last fire time
and last reason persist in `<config dir>/staff_schedule_state.json`.
If the cursor is stale by two or more slots (for example the scheduler was
disabled for weeks), it is reseeded to _now_ on the next evaluation, so
`next_fire` is always a future slot and the node does not replay old ones;
a single missed slot still fires once on wake.

The **holds list** (`staff/holds.py`) is `<config dir>/staff_holds.json`,
seeded on first load from the `holds:` lists of the role YAML (same text on
several roles merges into one hold). Each hold is `{id, text, set_on,
lifted_when, applies_to, active}`; `PUT /api/staff/holds` replaces the whole
list. Lifting a hold means `active: false` (or removing it).

## Dispatch exclusions (#2503)

An exclusion marks a repo (or one issue in it) as owned by a peer session or lane, so
the hub refuses to dispatch onto it. It replaces the orchestrator's `DO_NOT_DISPATCH.txt`.
Entries (`staff/exclusions.py`, `<config dir>/staff_exclusions.json`, override
`STAFF_EXCLUSIONS_FILE`): `{id, repo, issue, path_glob, owner, reason, created_by,
created_at, expires_at}`. `issue: null` excludes the whole repo; `repo` matches by name,
case-insensitively, ignoring any `org/` prefix; `path_glob` narrows the entry to prompts that
declare a matching path (backticked paths); an expired entry never blocks. Re-posting the same
repo/issue/glob replaces the entry. Routes also exist under `/api/v1/staff`; writes use the
`staff.holds.write` scope and are audited (`hold_set` / `hold_clear`, target `exclusion:<id>`).

Enforcement: `POST /api/staff/{role}/run` (including dry runs, and every caller of
`dispatch_service.dispatch_staff_run`) returns **409** with `detail.code = dispatch_excluded`,
`owner`, `reason` and `expires_at` before any run row exists. The scheduler skips an excluded
repo's slot (`last_reason`: `excluded: <owner>: <reason>`) and auto-retry declines. The
scheduler and retry have no issue, so they honour whole-repo entries only. `GET
/api/staff/summary` reports `exclusions_active`. Import an existing list with
`python scripts/import_dispatch_exclusions.py DO_NOT_DISPATCH.txt` (dry run; `--apply` posts
using `$RUNNER_DASHBOARD_URL` / `$RUNNER_DASHBOARD_TOKEN`).

## Claim-aware admission (#2562)

Other actors work the same backlog (`claim:codex`, `claim:cursor-agent`, `claim:claude`, shell
orchestrators). Before a run is admitted on an issue or PR, `staff/claim_guard.py` reads the target's
GitHub labels (one REST call through `gh_utils.gh_api`) and, for issues, the open PRs (cached 30 s) for a
closing keyword (`Closes #N`). Any `claim:*` label other than RD's own (`claim:staff`,
`claim:issue-remediator`, `claim:pr-remediator`) or a closing PR returns **409**
(`claimed_elsewhere` / `closing_pr_exists`). Dispatch exclusions, active runs and local runner leases keep
their own checks. A GitHub failure never silently passes: manual dispatch admits with
`claim_check: "unavailable"` + `claim_warning` in the response, the scheduler skips the slot with the
reason (fail closed).

Operators (`staff.admin`: operator/admin roles) may send `force_claim_override: true` with a non-empty
`claim_override_reason`; it also bypasses the open-PR duplicate guard and is audited as
`dispatch.claim_override`. Config: `STAFF_CLAIM_GUARD=0` disables the whole check;
`STAFF_CLAIM_LABEL_APPLY=0` stops RD from labelling. An admitted issue run gets `claim:issue-remediator`
(or `claim:pr-remediator`, else `claim:staff`) and loses it when the run is succeeded/failed/cancelled and
no other staff run targets the issue (a `claim_label` run event makes the removal survive a hub restart).
The scheduler's role slots carry no issue today; the gate applies to any scheduled request that does.

## Liveness (#1209)

The Codex desktop sweeps stopped on 2026-05-27 and nobody noticed for four
months because nothing watched "when did this job last succeed". The Staff
Hub watches. `backend/staff/liveness.py` derives, for every dispatchable role
with a `schedule`, one row in the node's board `liveness` list:

| Field                                    | Meaning                                                                    |
| ---------------------------------------- | -------------------------------------------------------------------------- |
| `last_success`                           | `ended_at` of the latest `succeeded` run for the role in this node's store |
| `last_attempt`                           | `created_at` of the latest run of any status                               |
| `last_fired`                             | the scheduler's `last_fired` for the role (`staff_schedule_state.json`)    |
| `next_fire`, `expected_interval_seconds` | next slot after now, and the gap to the slot after that                    |
| `status`                                 | `ok` · `late` · `dead` · `never`                                           |

**How to read the badge.** `ok`: the last success is younger than 1.5
intervals. `late`: older than 1.5 intervals (one missed slot plus slack).
`dead`: older than 3 intervals, or the scheduler has fired the role (or a run
exists) and it has never succeeded — a still-running first attempt shows as
`late`. `never`: no run and no fire yet, which is normal for a freshly added
role until its first slot. Only `late` and `dead` rows are alerts.

The hub board (`GET /api/staff/board` with peers) keeps each node's list under
`machines[<name>].liveness` and lifts the late/dead rows of every **online**
node, tagged with `machine`, into `liveness_alerts`; `GET /api/staff/summary`
carries the same `liveness_alerts`. The Staff tab's Board panel shows them as
a warning list above the machines. No GitHub call is involved: stopping the
scheduler on one node turns that node's roles `late` then `dead` on the hub
from the stores alone.

A role turning `dead` also records a `staff_role_dead` fleet event (severity
`warning`, `node` = the machine) in the fleet event log, once per role per six
hours (in-memory debounce, evaluated whenever the local board is built).

**What to do.** `late`: check `GET /api/staff/schedule` for the blocker
(`outside run window`, a hold, an active run, budget) and `/api/staff/runs?role=`
for the last failure. `dead`: the scheduler on that node is not running
(`STAFF_SCHEDULER_ENABLED`, service down) or every attempt fails — read the
last run's events, fix, then dispatch the role by hand; the row returns to
`ok` on the next success.

## PR consolidation (#1213)

Owner decision relayed 2026-09-22 (RM#1690): when a repository has many open
PRs the fleet folds them into **one PR per repository** instead of draining
them one at a time. A role opts in through its YAML:

```yaml
strategy:
  consolidate_when:
    open_prs: 6 # repo's open non-draft PRs
    utilisation_pct: 70 # fleet runners busy / online
```

`backend/staff/consolidation.py` evaluates the block whenever a run for the
role has a repository — in the scheduler tick and in `POST /api/staff/{role}/run`
(dry run and real dispatch alike). Inputs: the open non-draft PR count from
`gh api --paginate /repos/<org>/<repo>/pulls?state=open` and the utilisation
`busy_runners / online_runners` from the capacity provider the Conductor gate
uses (`orchestrator_api`). The mode is `consolidate` when **every** configured
threshold is met (a key left out is always met) and `serial` otherwise; if
either input cannot be fetched the mode is `serial` with the reason
`inputs unavailable`, so a GitHub outage never blocks a slot.

The decision is injected into the prompt as one paragraph
(`Consolidation mode: consolidate — <reason>. Fold the eligible open PRs of this
repository into ONE PR; exclusions: draft, do-not-merge, do-not-automate,
claim:local, PRs of other live sessions, workflow changes, bot snapshot PRs
that delete main lines. Never cancel or re-run other PRs' CI.`, or the serial
variant) and surfaces as:

| Where                                       | Field                                                                                                                                                                               |
| ------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /api/staff/roster`                     | `roles[].strategy` (the raw block; the Roster card shows the threshold)                                                                                                             |
| `POST /api/staff/{role}/run` with `dry_run` | `plan.consolidation` = `{mode, reason, threshold}` (the Assign preview shows it)                                                                                                    |
| run records                                 | `strategy_mode` (`consolidate` / `serial` / empty when not applicable)                                                                                                              |
| run records                                 | `outcome`, e.g. `consolidated 12 PRs into #1801`, parsed case-insensitively from the final `STAFF_RESULT:` line (`consolidated N PRs into #M`); shown in the run log and run detail |

Both run columns are additive (`PRAGMA`-guarded `ALTER TABLE`, like
`cost_method`); older nodes simply omit them.

## Environment

| Variable                            | Default                                                                         | Meaning                                                                                                                                                                                                                                                |
| ----------------------------------- | ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `STAFF_SCHEDULER_ENABLED`           | `1`                                                                             | `0`/`false` keeps the scheduler thread from starting                                                                                                                                                                                                   |
| `STAFF_HOLDS_FILE`                  | `<config dir>/staff_holds.json`                                                 | Holds list                                                                                                                                                                                                                                             |
| `STAFF_EXCLUSIONS_FILE`             | `<config dir>/staff_exclusions.json`                                            | Dispatch exclusions                                                                                                                                                                                                                                    |
| `STAFF_SCHEDULE_STATE`              | `<config dir>/staff_schedule_state.json`                                        | Per-role cursor / last fired                                                                                                                                                                                                                           |
| `STAFF_ROLES_DIR`                   | sibling `Repository_Management/staff/roles`                                     | Role YAML directory                                                                                                                                                                                                                                    |
| `STAFF_RUNS_DB`                     | `<config dir>/staff_runs.sqlite3`                                               | Run store                                                                                                                                                                                                                                              |
| `STAFF_REPOS_ROOT`                  | `~/Repositories`, `~/actions-runners/repos`, `/mnt/c/Users/<user>/Repositories` | Where checkouts live (`os.pathsep` list)                                                                                                                                                                                                               |
| `STAFF_OLLAMA_URL`                  | `127.0.0.1:11434` if listening, else the WSL default gateway `:11434`           | Ollama server for the `ollama` and `claude-ollama` providers                                                                                                                                                                                           |
| `STAFF_WORKTREES_ROOT`              | `<first repos root>/_staff_worktrees`                                           | Worktree location                                                                                                                                                                                                                                      |
| `STAFF_RM_ROOT`                     | sibling `Repository_Management`                                                 | Lease ritual scripts                                                                                                                                                                                                                                   |
| `STAFF_RM_PYTHON`                   | `python3` / `python`                                                            | Interpreter for the RM scripts                                                                                                                                                                                                                         |
| `STAFF_MAX_CONCURRENT_RUNS`         | `3`                                                                             | Runs executing at once on this node                                                                                                                                                                                                                    |
| `STAFF_RUN_TIMEOUT_SECONDS`         | `14400`                                                                         | Hard stop per run                                                                                                                                                                                                                                      |
| `STAFF_PEER_TIMEOUT_SECONDS`        | `6`                                                                             | Per-peer timeout for board fan-out (forwarded dispatches allow 5×)                                                                                                                                                                                     |
| `STAFF_PEER_LOOKUP_TIMEOUT_SECONDS` | `2.5`                                                                           | Total peer run/session discovery deadline and per-peer wait. Positive finite seconds; invalid values use the default. HTTP requests also obey `STAFF_PEER_TIMEOUT_SECONDS`, so raise that transport limit too when choosing a longer discovery budget. |
| `STAFF_BUDGET_USD_PER_DAY`          | `0` (unlimited)                                                                 | Fleet-wide daily ceiling reported by `/api/staff/usage`                                                                                                                                                                                                |
| `STAFF_WALL_USD_PER_MIN`            | unset                                                                           | `provider=rate,...` wall-time fallback for providers without token accounting                                                                                                                                                                          |
| `STAFF_QUOTA_STATE`                 | `<config dir>/staff_quota.json`                                                 | Newest plan-window snapshot per account (#1587)                                                                                                                                                                                                        |
| `STAFF_CODEX_SESSION_DIRS`          | `$CODEX_HOME/sessions` or `~/.codex/sessions`                                   | Codex session-log dirs read for its plan windows (`os.pathsep` list)                                                                                                                                                                                   |
| `STAFF_QUOTA_CEILING_PERCENT`       | `85`                                                                            | Window share a run may start at when the role sets no `budget.max_window_percent` (#1588)                                                                                                                                                              |
| `STAFF_DISABLED_PROVIDERS`          | unset                                                                           | Comma-separated providers turned off on every dispatch path, e.g. `gemini` (#1597)                                                                                                                                                                     |
| `CLAUDE_CONFIG_DIR`                 | unset (CLI uses `~/.claude`)                                                    | Service-owned Claude seat; required under `ProtectHome=read-only` (see Node setup)                                                                                                                                                                     |
| `GIT_CONFIG_GLOBAL`                 | unset                                                                           | Isolated git config for staff clones and pushes (see Node setup)                                                                                                                                                                                       |
| `STAFF_ALLOW_OPERATOR_TOKEN`        | unset                                                                           | Set to `1` only to let staff runs fall back to the dashboard's operator `GH_TOKEN` when App minting fails (#2038)                                                                                                                                      |

### NVIDIA NIM client (#5042)

`staff/nvidia_nim_client.py` posts OpenAI-shaped chat completions to NVIDIA NIM. The route is
double-gated: `STAFF_NVIDIA_NIM_ENABLED` must be `true` **and** `NVIDIA_NIM_API_KEY` must be set,
otherwise `nim_configured()` is `False` and calls fail closed.

The free tier allows 40 RPM per key and the whole node shares one key, so every call first takes
a slot from `staff/cross_process_rate_limit.py` — a JSON timestamp file updated under an OS file
lock (`flock` / `msvcrt.locking`), not an in-process bucket. The cap is **20 RPM** and
`NVIDIA_NIM_RPM_LIMIT` may only lower it; larger values are clamped. A denied slot raises
`NimRateLimited` before any HTTP request, and a corrupt state file or unobtainable lock raises
`RateLimitUnavailable` (fail closed, never unmetered traffic).

| Variable                   | Default                               | Meaning                                                |
| -------------------------- | ------------------------------------- | ------------------------------------------------------ |
| `STAFF_NVIDIA_NIM_ENABLED` | unset (disabled)                      | `true` opts this host into the NIM route               |
| `NVIDIA_NIM_API_KEY`       | unset                                 | `nvapi-…` key; required in addition to the enable flag |
| `NVIDIA_NIM_BASE_URL`      | `https://integrate.api.nvidia.com/v1` | OpenAI-compatible base, no trailing `/v1` duplication  |
| `NVIDIA_NIM_MODEL`         | `meta/llama-3.3-70b-instruct`         | Default model for `chat_completion` / `complete_text`  |
| `NVIDIA_NIM_RPM_LIMIT`     | `20`                                  | Requests/minute; values above 20 are clamped to 20     |
| `NVIDIA_NIM_RATE_STATE`    | `<config dir>/nvidia_nim_rate.json`   | Shared cross-process budget file (one per node)        |

The library embedder (`library/embeddings.py`) is local-only: `embed_texts_ollama` refuses a
non-private `/api/embed` base URL (loopback, RFC 1918, link-local, Tailscale `100.64.0.0/10`, or
`localhost`) and refuses `:cloud` model tags, because the local daemon proxies those to Ollama's
cloud. Both refusals raise `PrivateEmbeddingViolation` before the HTTP request is made.

### GitHub credentials per run (#2038, #2051)

Staff runs no longer inherit the operator's personal `GH_TOKEN`. Before each subprocess
starts, the runner mints a short-lived **GitHub App installation token** (same App as the
dashboard API) scoped to the run's repository and to the minimal permissions implied by the
role (`contents`, `pull_requests`, `issues`, `workflows`, `checks`). The child environment
sets bootstrap `GH_TOKEN` / `GITHUB_TOKEN`, strips inherited operator tokens and every
`GITHUB_APP_*` private-key variable, and wires **refresh** so long runs are not capped at
the one-hour installation TTL:

- On the **fleet hub** (`MACHINE_ROLE=hub`), tokens are minted locally with the hub's
  `GITHUB_APP_*` credentials.
- On **spoke nodes** (`MACHINE_ROLE=node`), the dashboard calls
  `POST /api/fleet/run-token` on `HUB_URL` with `HUB_FLEET_TOKEN` and `X-Fleet-Node`
  (the node's registry name). The hub mints the installation token and returns it with
  its expiry. The GitHub App private key never leaves the hub.
- `git` uses a credential helper (`staff.github_git_credential`) that calls
  `POST /api/staff/runs/{id}/github-credential` with the run's `FLEET_API_TOKEN` (on the
  node this re-requests a token from the hub through the same path).
- `gh` is wrapped on `PATH` (`staff/wrappers/gh`) and refreshes the token the same way
  before each invocation.

When minting fails, the run **fails closed** with `failure_class=auth_error`. On the hub only,
`STAFF_ALLOW_OPERATOR_TOKEN=1` enables an explicit operator-PAT fallback; spoke nodes never
use operator `GH_TOKEN` for staff runs. Operator `GH_TOKEN` in `~/.config/runner-dashboard/env`
remains for dashboard polling and API fallback only; agents act as the GitHub App.

## Fleet focus (#1239)

Every staff prompt ends with the role instructions, the target, the PR-consolidation paragraph (when
the role has one), a **Fleet focus** paragraph and the fleet rules. Fleet focus lists at most five items
from `GET /api/priorities`: active items from the latest board meeting whose project names the run's
repo, and operator directives scoped to that repo or `*`. The agent is told to prefer work that advances
them and never to contradict a directive. The paragraph appears as `focus` in a dry-run plan
(`"dry_run": true`). A node without the priorities module or an RM checkout just omits it.

## Node setup (#1223)

Verified machine state, deployment identity, provider health evidence, network
configuration, and rollback paths are recorded in the
[node-b worker runbook](operations/node-b-staff-worker.md) and
[node-a worker runbook](operations/node-a-staff-worker.md). Check their
verification dates and the live API before assuming the recorded state still holds.

A node that runs staff roles needs four things beyond the dashboard install. hub-a was set up this
way on 2026-09-22; `_deploy/node_bootstrap_staff_hub.sh` in the operator workspace does all of it.

1. **systemd drop-in** `/etc/systemd/system/runner-dashboard.service.d/staff-hub.conf`. The provider CLIs are
   Node/V8 (they need W^X memory) and keep state in the home directory, which the unit mounts read-only:

   ```ini
   [Service]
   MemoryDenyWriteExecute=false
   ReadWritePaths=%h/.claude %h/.claude.json %h/.codex %h/.gemini %h/.antigravity %h/.cache %h/.local/share
   ReadWritePaths=%h/staff-repos %h/staff-worktrees %h/.config/gh %h/.cursor %h/.config/cursor
   ```

   Create each path before `daemon-reload`. A missing `ReadWritePaths` entry stops the unit from starting.

2. **Service-owned Claude config**: `CLAUDE_CONFIG_DIR=~/.config/runner-dashboard/claude` in the service env.
   Under `ProtectHome=read-only` the Claude CLI cannot create its `~/.claude.lock` / `~/.claude.json.lock`
   lock directories, so it never refreshes its 8-hour OAuth access token. Every run after expiry then fails
   with `401 OAuth access token has expired`. Inside the writable config directory the lock is
   `~/.config/runner-dashboard/claude.lock`, which the unit can create. Log the seat in once with
   `CLAUDE_CONFIG_DIR=~/.config/runner-dashboard/claude claude auth login`, or copy `~/.claude/.credentials.json`
   into it. A login in the plain shell does not update the service's copy.
3. **Isolated git config**: `GIT_CONFIG_GLOBAL=~/.config/runner-dashboard/staff.gitconfig` with the user identity
   and a credential helper that returns `gh auth token`. Runner hosts' `~/.gitconfig` can collect CI-written
   token rewrites (#1216) that break private clones.
4. **Linux-side clones**: `STAFF_REPOS_ROOT=~/staff-repos` (blobless clones) and
   `STAFF_WORKTREES_ROOT=~/staff-worktrees`. Git inside WSL cannot use worktrees that Windows git created
   under `/mnt/c`.

### Live Repository Management source (#1258)

Use the dedicated **Linux** clone on `main`, with these absolute paths in
`~/.config/runner-dashboard/env` (back up that file before changing it):

```ini
STAFF_RM_ROOT=/home/fleet-operator/staff-repos/Repository_Management
STAFF_ROLES_DIR=/home/fleet-operator/staff-repos/Repository_Management/staff/roles
GIT_CONFIG_GLOBAL=/home/fleet-operator/.config/runner-dashboard/staff.gitconfig
```

Keep the former `~/staff-bundle/rm` directory for rollback; it is no longer the
role source after migration. Preserve each node's scheduler setting: node-b
and node-a stay at `STAFF_SCHEDULER_ENABLED=0`; hub-a owns scheduling.

Install the packaged `deploy/systemd-user/runner-dashboard-rm-sync.service` and
`.timer` into `~/.config/systemd/user` (back up existing units first), then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now runner-dashboard-rm-sync.timer
systemctl --user start runner-dashboard-rm-sync.service
systemctl --user status runner-dashboard-rm-sync.timer --no-pager
```

This assumes the normal `~/actions-runners/dashboard` deployment. Adjust the
unit paths for a different deployment. Enable user lingering if this user
manager is not kept running (`sudo loginctl enable-linger "$USER"`). The timer
runs independently of the staff scheduler, including on worker nodes. It fetches
at most once per 15 minutes, with a persisted throttle, and only fast-forwards
clean `main`. Dirty, untracked, ahead, diverged or non-main checkouts are skipped
and logged; fetch failures do not interrupt the dashboard. Existing Git
`refs/staff-rm-backups/bak-<date>` preserve every pre-update tracked tree. Never
reset or clean a skipped checkout automatically. Use `systemctl --user start`
for manual checks so the oneshot unit serializes invocations.

The dashboard rereads YAML on each roster/run/scheduler evaluation; it has no
role cache to restart. The timer alternative deliberately keeps Git/network work
outside request and scheduler threads. `/api/staff/roles` aliases `/roster`.
`/api/staff/board?local=1` includes `rm_source` with last checked commit,
commit/check ages in seconds, status, reason and backup ref. `not_checked` means
the timer has not reported this configured clone. A stale check age means the
timer is not refreshing, even if the commit itself happens to be current.

**Holds trap:** the first read seeds a missing holds file from role YAML. Preserve
and back up the existing `staff_holds.json` during migration; do not delete it to
refresh roles. After switching and restarting once to reload the env, inspect
`GET /api/staff/schedule`: worker roles' `hold` fields must be empty. Review and
explicitly lift stale seeded holds through the holds API if present; do not clear
unrelated operator holds. Future role fast-forwards need no dashboard restart.

### Ollama for WSL (#1257)

Keep Windows Ollama's **Expose to network** setting off. Remove non-loopback
`OLLAMA_HOST` values from User/Machine settings as the owner and restart Ollama.
The server must listen on `127.0.0.1:11434`. Do not use mirrored networking.
Leave `STAFF_OLLAMA_URL` unset: the provider discovers the WSL default gateway.

From a checkout containing this change, inspect the plan in PowerShell:

```powershell
powershell.exe -NoProfile -File .\deploy\windows\ollama-wsl-bridge.ps1 -Install -DryRun
```

The **owner**, in an elevated PowerShell, installs it with the same command
without `-DryRun`. node-b's earlier manually configured bridge requires the
explicit `-AdoptExisting` flag on both commands; adoption only accepts its exact
narrow address/subnet/interface rule and loopback forward. Foreign resources
are refused, including conflicting port 11434 forwards and same-name tasks.

The script copies itself into `%ProgramData%\RunnerDashboard\OllamaWslBridge`,
secured for administrators/SYSTEM writes, and registers hidden highest-privilege
SYSTEM task `StaffHub-Ollama-WSL-Bridge`. Startup, logon and five-minute retry
triggers discover an already-running WSL adapter; the task does not start WSL
as SYSTEM. A missing adapter causes a safe wait. Repeated unchanged runs do
not create backups or rewrite rules. An IP change replaces only owned forwards.
Port 8321 and the existing `WSL-PortForward` task are untouched.

The single `StaffHub-Ollama-WSL` firewall rule permits inbound TCP 11434 only
on the discovered WSL interface, local IPv4 address and WSL subnet. Broad inbound
`ollama.exe` rules with remote `Any` are backed up and **disabled**, never deleted.
Portproxy dumps, firewall/filter XML, task XML, prior script/state and JSON result
backups remain in that ProgramData directory. `result.json` records the last
change; Task Scheduler records execution status. `-Uninstall` disables the task
and owned firewall rule and removes only backed-up owned forwards, retaining files.
Rollback is owner-reviewed from those backups; do not restore an entire portproxy
dump blindly over other forwards added since the backup.

After installation, after WSL shutdown/restart, and after a Windows reboot,
verify from a WSL script file:

```bash
gateway=$(ip route | awk '/default/{print $3; exit}')
curl --fail --max-time 10 "http://$gateway:11434/api/version"
```

Then run the `ollama` and `claude-ollama` dashboard ad-hoc health checks and
confirm both reach `succeeded`. From a different tailnet host, port 11434 must
remain unreachable. These are operator acceptance steps; dry-run tests do not
establish reboot or external-connectivity success. node-b remains scheduler-off.

### Node LAN addressing: duplicate-address outages (#1270)

A node that reboots can be handed a DHCP address that another LAN device still
uses. Windows then logs System/Tcpip event **4199** ("duplicate IP address"),
and the node loses DNS, internet and Tailscale although its services recover.
This happened to node-b on 2026-09-23. The other device kept answering ARP,
but not ping, for an address outside the router's lease table. Typical sources
are TVs, cameras and IoT devices with a static address inside the DHCP pool, or
devices that keep an old lease across a router or mesh-node restart. Firewall
settings and the Ollama bridge play no part. Do not disable firewall profiles
to diagnose it.

**Prevent (owner, on the router or mesh app):**

- Give every staff node a DHCP reservation, tied to the MAC of its active LAN
  interface. On eero: _Settings → Network settings → Reservations & port
  forwarding_.
- Find the conflicting device by its MAC in the router's client list. Give it a
  reservation too, or move its static address outside the DHCP pool.
- Turn off random/private hardware addresses on the node's Wi-Fi profile, so the
  reservation matches.
- Keep one active interface per node on the LAN. A wired node with Wi-Fi also
  joined to the same network can keep an expired Wi-Fi lease or a `169.254.x`
  address that confuses route selection.
- Record node MACs and reservations in the private deploy notes, not in this
  public repository.

**Diagnose (read-only), on the node:**

```powershell
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Tcpip'; Id=4199; StartTime=(Get-Date).AddDays(-1)} |
  Format-List TimeCreated, Message
Get-NetNeighbor -AddressFamily IPv4 | Where-Object State -ne 'Unreachable' |
  Group-Object LinkLayerAddress | Where-Object Count -gt 1   # one MAC on many IPs = stale entries or a bridge
```

To compare what two nodes see for the conflicting address, run on each:
`Test-Connection -Count 1 -Quiet <ip>`, then `Get-NetNeighbor -IPAddress <ip>`. A MAC with
no ping reply is a device holding that address.

**Recover:** reconnect the adapter, or run `ipconfig /release` then `ipconfig /renew`,
to get a different lease. Then fix the router reservations so the next reboot
does not repeat it.

## Three-node fleet acceptance (#1273)

The Staff Hub operates across three primary hardware nodes:

1. **hub-a** — The dedicated fleet scheduler (`STAFF_SCHEDULER_ENABLED=1`).
2. **node-b** — Worker node (`STAFF_SCHEDULER_ENABLED=0`). Runbook: [node-b worker runbook](operations/node-b-staff-worker.md).
3. **node-a** — Worker node (`STAFF_SCHEDULER_ENABLED=0`). Runbook: [node-a worker runbook](operations/node-a-staff-worker.md).

### Unified Acceptance Standard

All nodes must pass the single unified acceptance test:

```bash
deploy/staff-node-acceptance.sh [--role worker|scheduler] [--run-ad-hoc] [--expect-sha SHA]
```

The fleet is accepted when all three nodes pass `--run-ad-hoc --expect-sha <main SHA>` against the same commit. Redeploy every node to that commit first.

### Fleet Qualification Matrix

| Dimension                     | hub-a                                      | node-b                                     | node-a                                     |
| ----------------------------- | ------------------------------------------ | ------------------------------------------ | ------------------------------------------ |
| **Role**                      | Scheduler                                  | Worker                                     | Worker                                     |
| **`STAFF_SCHEDULER_ENABLED`** | `1`                                        | `0`                                        | `0`                                        |
| **Deployment**                | 4.10.0+ on loopback `:8321`                | 4.10.0+ on loopback `:8321`                | 4.10.0+ on loopback `:8321`                |
| **Live RM Source**            | `~/staff-repos/Repository_Management`      | `~/staff-repos/Repository_Management`      | `~/staff-repos/Repository_Management`      |
| **Sync Timer**                | `runner-dashboard-rm-sync.timer`           | `runner-dashboard-rm-sync.timer`           | `runner-dashboard-rm-sync.timer`           |
| **User Lingering**            | Enabled (`Linger=yes`)                     | Enabled (`Linger=yes`)                     | Enabled (`Linger=yes`)                     |
| **Git Config**                | `staff.gitconfig` (gh auth helper)         | `staff.gitconfig` (gh auth helper)         | `staff.gitconfig` (gh auth helper)         |
| **Windows Ollama**            | Bound `127.0.0.1:11434`                    | Bound `127.0.0.1:11434`                    | Bound `127.0.0.1:11434`                    |
| **Ollama WSL Bridge**         | `StaffHub-Ollama-WSL-Bridge` SYSTEM task   | `StaffHub-Ollama-WSL-Bridge` SYSTEM task   | `StaffHub-Ollama-WSL-Bridge` SYSTEM task   |
| **Provider Suite**            | Claude, Codex, Antigravity, Cursor, Ollama | Claude, Codex, Antigravity, Cursor, Ollama | Claude, Codex, Antigravity, Cursor, Ollama |
| **Worker Holds**              | N/A (manages holds)                        | Zero blocking worker holds                 | Zero blocking worker holds                 |

### Acceptance Criteria Checklist

1. **Deployment & API**: `curl -fsS http://127.0.0.1:8321/api/health` returns top-level status `healthy`, at the expected commit.
2. **Identity**: `gh auth status` confirms valid WSL GitHub authentication with no embedded tokens.
3. **CLIs**: Node v24 LTS in PATH; `claude`, `codex`, `agy`, `cursor-agent`, `grok` executable.
4. **Service Drop-in**: `staff-hub.conf` has `MemoryDenyWriteExecute=false`, provider PATH, and all required `ReadWritePaths`.
5. **Dynamic Role Sync**: `rm_source` in `/api/staff/board?local=1` reports status `updated` or `unchanged`, checked within the last hour; active timer refreshes at most every 15 min.
6. **Holds**: `/api/staff/schedule` reports no worker roles blocked by active holds.
7. **Scheduler Invariant**: Only hub-a runs with `STAFF_SCHEDULER_ENABLED=1`; worker nodes strictly enforce `0`.
8. **Ollama Reachability**: Gateway `11434/api/version` returns HTTP 200 without exposing Ollama to the physical LAN or Tailscale.
9. **Provider Verification**: Ad-hoc health check runs succeed with exit code 0 and emit `STAFF_RESULT: ok`.

## Provider Options (#1252)

| Provider        | Launch (unattended; never a permission bypass, #1586)                                                            | Models                                                                 |
| --------------- | ---------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| `claude`        | `claude -p --permission-mode dontAsk --permission-prompts none --allowedTools <list>`                            | Claude seat (`CLAUDE_CONFIG_DIR` service copy)                         |
| `codex`         | `codex exec --sandbox workspace-write --add-dir <git common dir> --json` (0.156+)                                | ChatGPT seat                                                           |
| `antigravity`   | `agy --print … --mode plan --model <id> --add-dir <wt>` (no permission bypass, #1586)                            | Google sign-in; default `gemini-3.8-flash-high`                        |
| `cursor-agent`  | `cursor-agent -p --output-format stream-json --sandbox enabled --trust --workspace <wt>`                         | Cursor subscription, incl. Grok (`grok-4.7-*`)                         |
| `grok`          | `grok -p … --output-format stream-json --allow … --deny … --no-auto-update -w <wt>` (never a bypass flag, #1586) | Standalone Grok CLI (SuperGrok plan; distinct from Cursor-hosted Grok) |
| `ollama`        | `codex exec --oss --local-provider ollama` with `CODEX_OSS_BASE_URL=<ollama>/v1`                                 | Any Ollama model; default `glm-5.3-flash:cloud`                        |
| `claude-ollama` | Claude Code with `ANTHROPIC_BASE_URL=<ollama>`, own `CLAUDE_CONFIG_DIR` (`.../claude-ollama`)                    | Any Ollama model; default `glm-5.3-flash:cloud`                        |
| `gemini`        | `gemini -p --approval-mode auto_edit --policy <generated> --output-format stream-json`                           | Google                                                                 |

Unattended runs use one shared shell allow-list and deny-list (`UNATTENDED_SHELL_ALLOW` /
`UNATTENDED_SHELL_DENY` in `backend/staff/adapters.py`), rendered as Claude `Bash(<prefix>:*)` tool rules
and as a Gemini policy file written to `<STAFF_WORKTREES_ROOT>/.policies/gemini.toml`. Anything
unlisted is refused, not prompted. Codex relies on its `workspace-write` sandbox (the worktree plus its
git common dir, network on) and Cursor on `--sandbox enabled`. A test fails if any unattended or chat
argv carries a bypass flag (`PERMISSION_BYPASS_FLAGS`).

Ollama models always run inside an agent harness (Codex or Claude Code), so they can edit, commit and
open PRs; bare `ollama run` chat cannot. On a NAT-mode WSL node the server is the Windows Ollama app,
reached through the default gateway. Pass `model` on a run to pick another Ollama model
(`kimi-k3:cloud`, `deepseek-v4-pro:cloud`, …) or another Cursor model (`cursor-grok-4.6-high`, …).

The separate `deepseek-api` panel provider uses Claude Code against DeepSeek's Anthropic-compatible API.
It is paid, disabled by default, excluded from board seats, ordinary staff chat, automatic fallback and
subscription-only panels. It requires an operator-configured `DEEPSEEK_API_KEY`,
`STAFF_DEEPSEEK_API_ENABLED=true`, explicit provider selection and `confirm_cost` on each panel request.
Only `deepseek-flash` and `deepseek-v4-pro` are accepted. Pricing shown is an estimate, not a spending cap;
obtain cost authorization before any live call. Credentials are never passed as command arguments.

Check a node with a short ad-hoc run (`POST /api/staff/ad-hoc/run` with `{"provider": "claude", "prompt": "..."}`)
and read `GET /api/staff/schedule`. Its `hold` column must be empty for scheduled worker roles.

## Usage and cost (#1200)

Every finished run gets a `cost_usd` and a `cost_method`: `reported` when the
CLI emitted cost (Claude stream-json), `token_table` from `backend/staff/pricing.py`
when only tokens are known, `wall_time` from `STAFF_WALL_USD_PER_MIN`, else
`none` (Codex plain-text output until `--json` is adopted; Ollama is free).
`GET /api/staff/usage` aggregates the store by provider, role or day and reports
the `STAFF_BUDGET_USD_PER_DAY` ceiling; `POST /api/staff/usage/export` appends
today's totals to the Repository_Management credit ledger.

## Subscription quota (#1587)

Every staff provider except the local ones (`ollama`, `claude-ollama`, `maxwell`) runs on a
subscription seat, so its real budget is a share of the plan's rolling windows, not dollars.
`GET /api/staff/quota` reports, per provider, its `billing` kind and the newest known windows
(`five_hour`, `seven_day`, each with `used_percent` and `resets_at`). The route only reads local
files and never runs a CLI, so asking costs no quota.

| Plan   | Source                                                                                                      |
| ------ | ----------------------------------------------------------------------------------------------------------- |
| Claude | `rate_limit_event` lines in every staff run's stream-json, plus `scripts/claude_statusline_quota.py`        |
| Codex  | `token_count.rate_limits` in the newest session logs under `STAFF_CODEX_SESSION_DIRS` (`~/.codex/sessions`) |

To keep Claude current between staff runs, set the status line of the account the node uses
(`$CLAUDE_CONFIG_DIR/settings.json`) to
`{"statusLine": {"type": "command", "command": "python3 <Runner_Dashboard>/scripts/claude_statusline_quota.py"}}`.
The artifact ships the script (#1608), so a node's deployed copy is
`~/actions-runners/dashboard/scripts/claude_statusline_quota.py`, replaced on every install. From a
Windows Claude Code account, run it through WSL with the deployed venv:
`wsl.exe -d Ubuntu -- /home/<user>/actions-runners/dashboard/.venv/bin/python /home/<user>/actions-runners/dashboard/scripts/claude_statusline_quota.py`.
Include the Windows interactive Codex log directory (`/mnt/c/Users/<user>/.codex/sessions`)
in `STAFF_CODEX_SESSION_DIRS` when Codex is also used from Windows. Windows past their reset
are dropped. `quota: null` means no source has been seen yet, not zero usage.

`GET /api/usage` also returns `providers` (#5221): one row each for Claude, Codex, Antigravity/Gemini,
Cursor, Grok, Qwen and Muse. `observed` is today's staff runs on the node in `observed_scope`, so
interactive and launcher-lane use is not counted. The limit and reset come from the local plan reader,
else a fresh Usage-Tracker snapshot; otherwise `limit_label` and `reset_label` read `Unknown`.

`GET /api/usage` now lists each known plan as a `<provider>_plan` percent source. The
April placeholder figures in `config/usage_sources.json` were removed (it is now an empty list).
`cost_usd` stays a list-price-equivalent effort figure for comparing runs; it is not a bill.

### Budget gate (#1588)

The plan windows are the budget. A role's ceiling is `budget.max_window_percent` in its role
file, else `STAFF_QUOTA_CEILING_PERCENT` on the node, else **85 %**.

- **Scheduler:** a role is due only while at least one of its providers is under the ceiling in
  every window. Otherwise the schedule shows `budget_reason: "quota: ..."`.
- **Provider choice:** the runner picks the first installed provider under the ceiling, so a role
  listing `claude, codex` moves to Codex while Claude's seven-day window is spent.
- **Manual dispatch** (`POST /api/staff/{role}/run`) answers **429** `budget_exceeded` when the
  chosen provider is over its ceiling or the role's USD cap is spent. Send `"ignore_budget": true`
  to run anyway; the dispatch audit entry then carries `ignore_budget` and the reason.
- Unknown quota never blocks: a provider with no source seen (Gemini, Cursor, agy) is treated as under.

Dollars are a notional effort figure: the Staff tab prints them as `≈ $`, and
`/api/staff/usage` totals carry `cost_basis: "notional"`. The budget day and the usage day
are the same: local midnight in the schedule timezone (`America/Los_Angeles`).
The Board shows a **Plan quota** panel from `GET /api/staff/quota`.

### Fleet provider failover chain (#2047)

Every dispatchable role uses the repo default chain in `config/provider_failover.json`
(codex → claude → antigravity → cursor-agent), filtered to the role's `providers` list.
Grok CLI (`grok`) is currently opt-in per role via `providers:` in `staff/roles/*.yml`
rather than the default failover chain, pending auth health (#4132) and usage tracking (#4133).
Per-provider models come from the role's **tier** (`routine` | `standard` | `complex`)
in `config/staff_model_tiers.json` unless the run or role overrides the model.
Explicit models must pass staff validation against the live catalog (`GET /api/models/catalog`,
seeded from each provider CLI; Claude accepts `claude-fable-5-2`, `claude-fable-5-1`,
`claude-opus-5-5`, and the `haiku` / `sonnet` / `opus` aliases). Board and fleet-decision
panel seats remain pinned to `claude-fable-5-1` until a dedicated seat cutover issue moves them.
Roles may **tighten** the order with `retry.failover_chain` (each step must stay in
`providers`); they cannot widen beyond allowed providers.

Before launch, the runner and scheduler skip providers that are **cooling down** on this
node after `provider_capacity`, `quota_exhausted`, or `rate_limited` failures.
`GET /api/staff/summary` exposes `providers_cooldown` per machine so Barb can see
when Codex or Claude will be healthy again. Cooldowns are durable: they persist to `staff_provider_cooldowns.json` in the dashboard
config dir (`STAFF_PROVIDER_COOLDOWNS_FILE` overrides) with wall-clock UTC expiry, written
atomically, so a hub restart does not forget a rate-limited provider. Expired entries are
pruned on load and read; a missing or corrupt file loads as empty (logged). With `machine: auto`, placement prefers an
online peer that still has a healthy chain provider.

When the whole chain is exhausted, the run moves to attention state
`providers_exhausted` (status `blocked`) with the earliest reset time — never dropped
silently. Each run records the attempted chain in `provider_chain` and the brief can
report _Codex was out, ran on Claude_.

### Declarative provider fallback (#2021)

Roles may declare `retry.provider_fallbacks` so a capacity or rate-limit failure on the
primary provider schedules another attempt on a backup without treating real task failures as
fallback triggers. `provider_capacity` (for example Codex _Selected model is at capacity_)
switches immediately; `rate_limited` uses the same-provider retry budget first.

Example for **pr-remediator** in Repository_Management `staff/roles/pr-remediator.yml` (land
there after this dashboard change is deployed):

```yaml
retry:
  provider_fallbacks:
    - when: [provider_capacity, rate_limited]
      from: codex
      to:
        provider: antigravity
        model: gemini-3.8-flash-high
```

### Turning a provider off (#1597)

Set `STAFF_DISABLED_PROVIDERS` in the node env file to a comma-separated list of provider ids,
e.g. `STAFF_DISABLED_PROVIDERS=gemini`, then restart the dashboard. Staff, dashboard and
Conductor spellings all match (`gemini`, `gemini_cli`, `gemini-cli`). A disabled provider:

- is never picked for a staff run or a retry, and an explicit request for it is rejected;
- does not keep a role due in the budget gate (no quota data no longer counts as headroom for it);
- is reported unavailable (`disabled on this node`) to quick dispatch, code requests, the agent
  dispatch router and CI remediation, and unhealthy to staff chat.

Roles keep listing it; removing it from the env re-enables it with no role edits.

## Fleet friction ledger and owner questions (#2502)

See [fleet-friction-ledger.md](fleet-friction-ledger.md): the friction ledger (`/api/v1/fleet/friction`), the owner-questions queue, summary counts and the importer.

## External Agent Clients (SC-F5, #1334)

External AI agents (Claude Code, Claude Cowork, Codex CLI, Grok Bot, Gemini) interact with the Staff Hub via the Fleet Coordination and Staff v1 API or the fleet MCP server.

- [**Connecting Agents to Fleet API**](agents/connect.md) — Comprehensive guide covering MCP tool registration, least-privilege token minting, and the SC-F3 troubleshooting table.
- [**Claude Code & Cowork Guide**](agents/claude.md) — Claude MCP setup, `staff.chat` token scopes, and conversing with Barb.
- [**Codex CLI Guide**](agents/codex.md) — `config.toml` MCP configuration, bot principals, and work-item tracking.
- [**Grok Bot Guide**](agents/grok.md) — Local-exec `curl` recipes, active Barb/Orchestrator roles, and remote connector notes.

## Panel repo grounding (#2511)

When a panel request includes `repos`, each expert seat runs with its working directory set to a disposable, read-only snapshot of `origin/main` (`git archive`: tracked files only, no `.git`, one folder per repo) and may use only read tools (Read, Grep, Glob; the CLI keeps its read-only flag), so it can verify the code it cites. The moderator still gets no tools. The snapshot is deleted when the panel ends. Set `ground_repos: false` to keep the old prompt-only behaviour (the Cartographer excerpt preload is unaffected). A repo with no local checkout, or an oversized one (> 400 MB), is skipped with a log line.

```bash
curl -sS -X POST http://localhost:8321/api/v1/staff/panels -H "Authorization: Bearer $DASHBOARD_TOKEN" -H "Content-Type: application/json" -H "X-Requested-With: XMLHttpRequest" -d '{"topic": "Does the heater model match the data?", "rounds": 2, "mode": "debate", "confirm_cost": true, "repos": ["Runner_Dashboard"], "experts": [{"name": "Ada", "perspective": "numerical methods"}, {"name": "Brook", "perspective": "experiments"}, {"name": "Cy", "perspective": "operations"}]}'
```

## Panel presets (#2511)

`GET /api/v1/staff/panels/presets` (scope `staff.read`) returns ready-made expert line-ups and the panel providers enabled on this hub. Every seat carries `provider` (default `claude`), `model` and `available`, which is `false` when that provider is switched off on this node or has no read-only chat mode. An unavailable seat is shown as unavailable, never silently swapped for another provider. `fleet-decision` is the fleet decision panel:

| Seat  | Perspective                                                      | Provider    | Model              |
| ----- | ---------------------------------------------------------------- | ----------- | ------------------ |
| Neon  | Systems efficiency, cost and latency, algorithmic rigor          | antigravity | `gemini-4-neon`    |
| Astra | Architecture, contracts, security boundaries and testability     | codex       | `gpt-6.2-astra`    |
| Fable | Skeptic: failure modes, edge cases and long-term maintainability | claude      | `claude-fable-5-2` |

`backend/staff/panel_models.py` (`PANEL_PRESETS`) is the source of truth for the seats; the Staff Console's new-panel form prefills them when the preset is picked. A finished panel appends a Barb turnover note (scope `panel`); a turnover failure is logged and never fails the panel. Add `repos` for read-only grounding (above).

`require_verified_subscription=true` is a separate opt-in policy. It rejects providers without an
independently verifiable subscription path, including API providers, Cursor and Antigravity. Thus the
default fleet-decision preset cannot pass this policy until Antigravity has a verified subscription
checker. Claude and Codex also fail closed when their credential or endpoint configuration is ambiguous.
Ordinary panels retain their configured provider and fallback behavior.

```bash
curl -sS http://localhost:8321/api/v1/staff/panels/presets -H "Authorization: Bearer $DASHBOARD_TOKEN" | jq '.presets[] | select(.id == "fleet-decision")'
```

## Not yet here (tracked in the epic)

The fleet deploy (#1201).

## Routing statistics and shadow advice (#2484)

Observability for a future learning router; nothing here changes provider or machine selection.

- **Success definition** (`backend/staff/run_outcome.py`, used by the report cards): a run is `success` only when it succeeded AND its verification is `verified`. `no_op` (succeeded with `no_change`, `not_applicable` or no verdict) and `cancelled` are neutral and excluded from the quality sample (`terminal_runs`, reported as `neutral_runs`). Infra failures (`rate_limited`, `quota_exhausted`, `auth_expired`, `provider_capacity`, `environment_error`, blocked runs, ...) never lower the quality score; they surface as `infra_failed_runs` and `availability`. `first_pass_*` additionally excludes runs that needed a later pr-remediator rework.
- **Where to read it**: `GET /api/v1/staff/report-cards`, `/leaderboard` (Wilson 95% CI in `first_pass_ci_95`, cost per success in `effective_cost_per_success_usd`).
- **Shadow mode**: set `STAFF_ROUTING_MODE=shadow` (default `off`). Each newly admitted run then gets one `routing_shadow` run event `{chosen, recommended, agrees, scores}`, where `recommended` is the best provider for the role and complexity tier from the last 14 days of runs. The router stays in shadow until a provider has n >= 8 scored runs: below that `recommended` is `null`. Advice failures are logged and swallowed; the chosen provider is never altered. The hook sits at the dispatch admission seam in `backend/staff/dispatch_service.py` (the selection itself is `failover_dispatch.select_provider_from_chain`).
- Override/feedback counts (`routing_feedback`) live in the conversation store and are not joined here yet.

### Code-read-only Codex runs

Roles with `permissions.code_read_only: true` can select Codex, Claude or
Antigravity. Codex runs use `exec --sandbox read-only`, including resumed runs;
they omit writable directory grants, the workspace-write network override and
approval bypass flags. Ordinary Codex runs retain their workspace-write sandbox.
The shared provider policy also permits Codex in read-only failover chains when
another provider is unavailable or auth-blocked. Model choices remain settings.

The read-only fence remains in effect: run GitHub App tokens request only read
permissions for contents, pull requests, issues, metadata and checks, regardless
of provider, so GitHub writes are not authorized. The RM `code-reviewer` role
already includes Codex; no role definition change is required.
