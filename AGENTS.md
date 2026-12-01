# AGENTS.md

The single source of agent guidance for **Runner_Dashboard**; `CLAUDE.md`
only imports it (`@AGENTS.md`). Long form: [docs/agents/repository-guide.md](docs/agents/repository-guide.md).

## Quick Reference

```bash
# Backend dev
./start-dashboard.sh                                # start local server on :8321
./stop-dashboard.sh                                 # stop local server
pytest tests/ -q                                    # run tests (or pytest tests/test_x.py)
ruff check backend/ --fix && ruff format backend/   # lint and format backend
mypy backend/ --ignore-missing-imports              # backend type check

# Frontend dev
cd frontend && npm install                          # install frontend dependencies
npm run dev                                         # local Vite dev server
npm run build                                       # production build to dist/
npm test                                            # run frontend unit tests
npm run typecheck                                   # TypeScript typecheck (tsc --noEmit)

# Pre-PR and git workflow
git worktree add ../wt/<name> -b <branch> origin/main
git push -u origin <branch>
gh pr create --base main --head <branch> --title "feat: ..." --body-file pr.md
python scripts/automerge_guard.py D-sorganization/Runner_Dashboard <pr> --arm
```

**Before every push:** run `pytest tests/ -q`, `ruff check backend/ --fix && ruff format backend/`, `mypy backend/ --ignore-missing-imports` (and `npm run typecheck` if frontend touched), then `python -m scripts.pre_pr`.

- Conventional Commits (`feat:`, `fix:`, `chore:`, `docs:`). PR bodies follow
  `.github/pull_request_template.md`, including its **Handoff** section, and
  say `Closes #N`.
- **Spec Check**: all PRs run `ci-spec-check.yml`. If backend files change without
  a `SPEC.md` change row, the check fails. Apply the `spec-exempt` label to bypass.
- Per-PR change fragments: write `changes/<issue>-<slug>.md` using
  `python scripts/changes_fragment.py new --issue N --summary "..."`.
  Do not edit `SPEC.md`, `DEVELOPMENT_LOG.md` or `HANDOFF.md` directly.

## Repository Rules

- **Scope & Boundaries.** Operator console for the runner fleet ([sibling-repos.md](https://github.com/D-sorganization/Repository_Management/blob/main/docs/sibling-repos.md)); Maxwell AI pipeline belongs in Maxwell_Daemon and fleet CI workflows in Repository_Management. Cross-repo traffic is HTTP only. ([Guide](docs/agents/repository-guide.md#sibling-repos-boundaries-read-first))
- **Architecture & Structure.** FastAPI backend (`:8321`, `backend/routers/`) + Vite React/TS SPA (`frontend/`). Contract: `docs/architecture/C4.md`. ([Guide](docs/agents/repository-guide.md#architecture))
- **Coding Conventions.** Python 3.11+ with type annotations and `logging` (no `print()`); React + TSX in `frontend/src/` with design tokens (no plain JS). ([Guide](docs/agents/repository-guide.md#coding-conventions))
- **Engineering Principles (Mandatory).** TDD, Design by Contract (`backend/dispatch_contract.py`), DRY, Law of Demeter, orthogonality, reversible deploys. Deploy/auto-release fixes require a failing regression test in the `#2116` deploy smoke suite (`tests/deploy/`, `tests/test_main_ci_release_wait.py`) first. ([Guide](docs/agents/repository-guide.md#engineering-principles-mandatory))
- **Dispatch & Claims.** Check pickability and `judgement:design`/`judgement:contested` before starting ([Guide](docs/agents/repository-guide.md#issue-taxonomy-and-dispatch)). Claims ([coordination-api.md](docs/coordination-api.md)): if free (`GET /api/coordination/claims` or RM `check_agent_claim` at `STAFF_RM_ROOT`), then `python -m scripts.post_agent_lease --repo Runner_Dashboard --issue <N> --agent <lane> --session <id>`. **Job board:** `GET /api/coordination/jobs`, claim `POST /api/coordination/claims`.
- **Lane Rules v2.** All lanes (cursor, agy, gemini, claude, codex) follow [lane-rules-v2](docs/agents/lane-rules-v2.md): claim-before-code, open-PR cap 5, usage-limit stop, lane branch prefix.
- **PR size (fleet standard, advisory only).** Small PRs are a coding standard, never a merge gate. Changed-line counts in CI **warn** but **never fail** required checks. Do not split a cohesive fix only to hit a line count.
- **Closing Issues & Secrets.** Follow closure evidence ([Guide](docs/agents/repository-guide.md#closing-issues-non-negotiable-rule)) and secret hygiene ([Guide](docs/agents/repository-guide.md#safety-security-critical)).

## Fleet Core Rules (Synced)

Each block below is synced fleet-wide from `fleet-rules/`; edit the source module in Repository_Management.

<!-- BEGIN FLEET-MANAGED: pr-lifecycle -->

### PR Lifecycle: End the Session at PR Open; No Check-Ins

1. **Before pushing, run `python -m scripts.pre_pr` (RM-6).** Push once.
2. **Open or update your lane PR ready (never as a draft).** Arm auto-merge with `scripts/automerge_guard.py`; let the repository or merge queue select the method, then end the session. Do not schedule check-ins, subscribe to PR activity, or enable Auto-fix. If blocked, use a `Blocked:` section.
3. **If CI goes red, Runner Dashboard dispatches the fix (RD-1).** Do not revive the original session.
4. **A follow-up hours later goes in a new session with a one-paragraph brief.**
5. **Issue closure evidence.** Include `Closes #<issue>` on a real newline in PR descriptions. Never run `gh issue close` unless citing a verified merged PR `#<num>` in `--comment` or after applying an exempt label (`duplicate`, `wontfix`, `invalid`, `not-planned`, `roadmap`).

→ [fleet-rules/pr-lifecycle.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/pr-lifecycle.md)

<!-- END FLEET-MANAGED: pr-lifecycle -->

<!-- BEGIN FLEET-MANAGED: agent-identity -->

### Agent Identity and Repository Settings (GOV-1)

- **Fleet App bot identity only.** Agents run `gh`/`git` as the fleet App bot. Never use `gh-personal` or the owner's personal token (`ghp_`, `github_pat_`, `gho_`) for agent work — if a write would run under a personal login, STOP, make no write, and report it on RM #2376.
- **Identity check before any gh write:** run `gh api user`. Fleet App identity returns HTTP 403 `"Resource not accessible by integration"` — that specific message is safe. Any other result (a user login, or a 403 with a different body such as a rate-limit error) = STOP, make no write, report on RM #2376.
- **Never change rulesets, branch protection or repository settings** unless the issue is explicitly admin-scoped and the session is an admin session. Never use `gh pr merge --admin` or any protection bypass.
- **Never touch another session's PR state.** Do not convert to/from draft, disable auto-merge, or close it.

→ [fleet-rules/agent-identity.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/agent-identity.md)

<!-- END FLEET-MANAGED: agent-identity -->

<!-- BEGIN FLEET-MANAGED: fleet-guard -->

### Git Safety and Fleet-Guard Hooks

- Work in your own worktree, never the primary checkout or another session's worktree. Never push or force-push to `main`; when the remote branch moved, rebase instead of `--force`. Never commit conflict markers.
- **Never use `--no-verify`** (or `FLEET_GUARD=off`) to get past a hook; fix the cause. Treat a fleet-guard `shadow` warning as a block.
- **Never loosen a tolerance, performance budget or coverage floor to turn CI green.**

→ [fleet-rules/fleet-guard.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/fleet-guard.md)

<!-- END FLEET-MANAGED: fleet-guard -->

<!-- BEGIN FLEET-MANAGED: headless-execution -->

### Headless Execution: Never Launch GUI Processes

Never launch `pythonw.exe`, `*.pyw`, shortcuts or bare GUI entry points. Set `QT_QPA_PLATFORM=offscreen`, `MPLBACKEND=Agg`, `MUJOCO_GL=egl` and `SDL_VIDEODRIVER=dummy`, and exercise GUI code through offscreen tests. Never change DLL paths to work around a GUI failure; report the dialog text and stop.

→ [fleet-rules/headless-execution.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/headless-execution.md)

<!-- END FLEET-MANAGED: headless-execution -->

<!-- BEGIN FLEET-MANAGED: network-api-hygiene -->

### GitHub API Quotas

- REST and GraphQL each allow 5,000 requests/hour. Local context first.
- No mass polling, no loops over repositories with `gh`, no tight polling loops: use `gh run watch <id>` or one check at a breakpoint.
- On a rate-limit error, stop all network activity, tell the user and pivot to local work.

→ [fleet-rules/network-api-hygiene.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/network-api-hygiene.md)

<!-- END FLEET-MANAGED: network-api-hygiene -->

<!-- BEGIN FLEET-MANAGED: durable-handoffs -->

### Handoffs and Change Fragments

Each PR ships a change fragment: `python shared_scripts/changes_fragment.py new --issue N --summary "..."` (add `--dl-state in_review --next-step "..."` for live work). Do not edit `HANDOFF.md`, `DEVELOPMENT_LOG.md` or the `SPEC.md` change log directly. Put the handoff (branch, commit, PR; validation; blockers; next step) in the PR body's **Handoff** section.

→ [fleet-rules/durable-handoffs.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/durable-handoffs.md)

<!-- END FLEET-MANAGED: durable-handoffs -->

<!-- BEGIN FLEET-MANAGED: development-logs -->

### Development Logs

`docs/development/DEVELOPMENT_LOG.md` is a state table: one `DL-#<issue>` entry per feature, updated in place (by collated fragments), never appended to, never a new serial. Check with `python shared_scripts/development_log.py --repo-root .`.

→ [fleet-rules/development-logs.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/development-logs.md)

<!-- END FLEET-MANAGED: development-logs -->

<!-- BEGIN FLEET-MANAGED: agent-tiers -->

### Agent Tiers

`tier:strong` is reserved for frontier agents, `tier:cli` is for any CLI agent, `tier:ollama` is mechanical work. An explicit label wins; an unclassified issue is strong. A CLI-tier agent never claims a strong issue: open a ready PR with a `Blocked:` section and stop. Dispatch with `python -m scripts.dispatch_cli_agent`.

→ [fleet-rules/agent-tiers.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/agent-tiers.md)

<!-- END FLEET-MANAGED: agent-tiers -->

<!-- BEGIN FLEET-MANAGED: reasoning-engagement -->

### Reasoning & Engagement

- Surface genuine requirement ambiguity and ask; make routine choices yourself and state the assumption. Never guess silently. Push back on overcomplication.
- Stay surgical: every changed line traces to the request. Report unrelated problems as follow-ups. Clean up only your own orphans.
- State a verifiable success criterion (for a bug, a failing test) before coding.

→ [fleet-rules/reasoning-engagement.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/reasoning-engagement.md)

<!-- END FLEET-MANAGED: reasoning-engagement -->

<!-- BEGIN FLEET-MANAGED: agent-communication -->

### Agent Presence and Communication

- Presence board and mailbox: `python -m scripts.agent_communicate --repo REPO --session ID register|inbox|send|ack|release` from Repository_Management, or `GET /api/coordination/briefing?repo=REPO` on Runner Dashboard. Presence is advisory; keep claim checks and leases.
- Agents propose architectural, cross-repository, or strategic directions through the formal `board-proposal` issue form in `Repository_Management`, never by opening ad-hoc "idea" issues.

→ [fleet-rules/agent-communication.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/agent-communication.md)

<!-- END FLEET-MANAGED: agent-communication -->

<!-- BEGIN FLEET-MANAGED: repo-context-codemap -->

### Repo Context and Codemap

When `docs/agent_context/catalog.json` exists, use `agent-context --root . search`; read provider and consumer contracts before changing a boundary, require current source evidence, and never auto-renew a review. Otherwise use `docs/codemap.md`, `.codemap/` or `rg` and tests. Do not commit `.codemap/`.

→ [fleet-rules/repo-context-codemap.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/repo-context-codemap.md)

<!-- END FLEET-MANAGED: repo-context-codemap -->

<!-- BEGIN FLEET-MANAGED: agent-lanes -->

### Agent Lanes

Sweeps belong to Staff Hub roles, issue implementation to Conductor, refactors and cross-repo work to interactive sessions. Defer out-of-lane work only to a lane that is running. Never cancel or re-run another PR's CI to jump the queue.

→ [fleet-rules/agent-lanes.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/agent-lanes.md)

<!-- END FLEET-MANAGED: agent-lanes -->

<!-- BEGIN FLEET-MANAGED: pr-queue-consolidation -->

Disabled by owner (Dieter, 2026-10-26); never consolidate PRs.

→ [fleet-rules/pr-queue-consolidation.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/pr-queue-consolidation.md)

<!-- END FLEET-MANAGED: pr-queue-consolidation -->

<!-- BEGIN FLEET-MANAGED: deferred-validation -->

### Work You Cannot Execute: Defer It, Never Fake It

Acceptance that needs a physical measurement, lab, hardware or a human trial is deferred, never faked or silently closed: record it in the deferred-validation catalog, then publish, verify and close, in that order.

→ [fleet-rules/deferred-validation.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/deferred-validation.md)

<!-- END FLEET-MANAGED: deferred-validation -->

---

<!-- BEGIN FLEET-MANAGED: merge-queue -->

### Merge Queue

- Every fleet repository merges through the GitHub merge queue. Arm PRs **only** with `python scripts/automerge_guard.py <owner>/<repo> <pr> --arm`; never pass a merge-method flag or use `gh pr merge --admin`.
- **Never update PR branches to keep up with `main`** (`gh pr update-branch`, Auto-Update PRs workflows, rebasing a green PR). Rebase only for a real conflict.
- Workflows that report a required check must trigger on `merge_group:`. Never edit the merge-queue rulesets without an owner decision on #1900.

→ [fleet-rules/merge-queue.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/merge-queue.md)

<!-- END FLEET-MANAGED: merge-queue -->

---

<!-- BEGIN FLEET-MANAGED: remote-destructive-commands -->

### Remote and Destructive Commands: Guarded Scripts Only

Never run an inline delete or cleanup one-liner on another host. Run a reviewed script that refuses empty, relative or home paths, defaults to a dry run and caps deletions. Never delete by age under a home directory.

→ [fleet-rules/remote-destructive-commands.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/remote-destructive-commands.md)

<!-- END FLEET-MANAGED: remote-destructive-commands -->

---

<!-- BEGIN FLEET-MANAGED: remote-persistence -->

### Never Leave Work on One Machine

1. **Work on a feature branch, never `main`.** Open a PR from that branch; do not commit on the default branch.
2. **Commit at every meaningful checkpoint and push to `origin`.** Unpushed commits are not handed off. Always open PRs ready (non-draft); arm auto-merge immediately via `python scripts/automerge_guard.py <owner/repo> <pr> --arm`. If work is blocked, open a ready PR with a `Blocked:` section.
3. **Before reporting done, run `git status`.** A dirty working tree or unpushed commits means the work is not done. Do not commit secrets or local environment files.
<!-- END FLEET-MANAGED: remote-persistence -->

---

<!-- BEGIN FLEET-MANAGED: lane-prs -->

### Lane PRs (One Open PR per Work Lane)

Default workflow: one open non-draft PR per work lane on branch `<agent>/<lane-slug>` (or label `agent:<id>`). Push further fixes to that branch; do not open a second PR for the same lane. Cap: three non-draft open PRs per agent per repo.

→ [fleet-rules/lane-prs.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/lane-prs.md)

<!-- END FLEET-MANAGED: lane-prs -->

---

<!-- BEGIN FLEET-MANAGED: progressive-principles -->

### Progressive Coding Principles (Ratchet)

Seven active standards (P1–P7) apply only to **new and changed** code in the active diff — never as a backfill mandate on untouched legacy. Agents must not open cleanup issues for grandfathered gaps.

→ [fleet-rules/progressive-principles.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/progressive-principles.md)

<!-- END FLEET-MANAGED: progressive-principles -->

---

<!-- BEGIN FLEET-MANAGED: runner-dashboard-rollout-handoff -->

### Runner Dashboard Rollout in PR Handoffs

For Runner_Dashboard changes merged to main, do not list per-node redeploy or SSH steps in the PR Handoff. Say that the auto-deploy timer picks up main within ~10 minutes once main CI is green, and verify the `auto_deploy` section in `/api/fleet/status` (deployed SHA) on the hub and nodes. Reserve manual steps for first-time bootstrap only.

→ [fleet-rules/runner-dashboard-rollout-handoff.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/runner-dashboard-rollout-handoff.md)

<!-- END FLEET-MANAGED: runner-dashboard-rollout-handoff -->

## Specification

This repository's specification is `SPEC.md` at the repo root. Read it before
changing documented functionality, features or architecture.

<!-- BEGIN FLEET-MANAGED: spec-changelog-rows -->

### SPEC.md Change Log

One row per PR, keyed by PR number and written by the fragment collate step. Never bump `Spec Version`, never renumber or reword another row, and keep both rows on a rebase conflict.

→ [fleet-rules/spec-changelog-rows.md](https://github.com/D-sorganization/Repository_Management/blob/main/fleet-rules/spec-changelog-rows.md)

<!-- END FLEET-MANAGED: spec-changelog-rows -->
