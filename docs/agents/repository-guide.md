# Runner_Dashboard Agent Guide

The long-form repository guidance for Runner_Dashboard. The short,
always-loaded version is the top of [`AGENTS.md`](../../AGENTS.md), which is the
single source of agent guidance (CLAUDE.md only imports it). This guide holds
the full text that AGENTS.md summarizes; it was relocated here unchanged by
[#1870](https://github.com/D-sorganization/Runner_Dashboard/issues/1870).
Fleet-wide rules live in [`Repository_Management/fleet-rules/`](https://github.com/D-sorganization/Repository_Management/tree/main/fleet-rules).

## Sibling repos & boundaries (read first)

`runner-dashboard` is the **operator console** in a three-repo fleet. The
canonical contract lives in
[`Repository_Management/docs/sibling-repos.md`](https://github.com/D-sorganization/Repository_Management/blob/main/docs/sibling-repos.md).
Read it before adding any cross-repo surface.

| Repo                                                                                | Role                                                                                     |
| ----------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| [`Repository_Management`](https://github.com/D-sorganization/Repository_Management) | Fleet orchestrator (workflows, skills, templates, agent coordination).                   |
| `runner-dashboard` (here)                                                           | Operator console — backend, frontend, deploy, every dashboard tab and `/api/*` endpoint. |
| [`Maxwell_Daemon`](https://github.com/D-sorganization/Maxwell_Daemon)               | Autonomous local AI control plane consumed by the Maxwell tab over HTTP.                 |

**Owned here:** every dashboard tab (Fleet, Org, Heavy, Workflows,
Remediation, Maxwell, Assessments, Feature Requests, Credentials, Reports,
Queue Health), every `/api/*` endpoint, dispatch envelope/contract, deployment
machinery, rollout machinery, the frontend bundle, stale-queue cleanup, dashboard-only
docs.

**Not owned here:** fleet-wide CI workflows (live in `Repository_Management`),
agent claim/lease protocol (lives in `Repository_Management`), the Maxwell AI
pipeline (lives in `Maxwell_Daemon`). The dashboard never imports from a
sibling repo at runtime — all cross-repo traffic is HTTP.

**Routing rule:** issues about the Maxwell pipeline → `Maxwell_Daemon`;
issues about fleet workflows / templates / skills → `Repository_Management`;
everything else dashboard-shaped → here.

## Multi-Agent Coordination

Before starting work on any issue, agents must acquire a coordination lease to
prevent redundant parallel work.

**Lease protocol (required for all agents):**

1. Read `docs/agent-coordination-strategy.md` for full protocol details.
2. Post a lease comment on the issue before beginning work:
   ```
   lease: <agent-id> expires <ISO-8601 timestamp +2h>
   ```
3. Renew the lease every 2 hours if work is ongoing.
4. Release the lease (or let it expire) when the PR is opened or work is abandoned.

The Agent Lease Reaper workflow sweeps expired leases every 30 minutes.
`claim:<agent>` labels are automatically removed when leases expire without an
open PR.

**Agent priority order** (highest wins redundancy conflicts):
`user > maxwell-daemon > claude > codex > jules > local`

## Issue Taxonomy and Dispatch

Before picking up an issue, agents must:

1. Read [`docs/issue-taxonomy.md`](../issue-taxonomy.md) — the canonical
   label taxonomy and dispatch contract.
2. Confirm the issue is **pickable** per the rules in that doc: state is
   `open`, no open PR references it, no active `claim:*` lease, and the
   issue's `complexity:*` label falls within the agent's skill tier.
3. Respect `judgement:design` and `judgement:contested` — **do not
   implement** from those issues without design consensus. See panel review
   rules below.
4. **Panel Review Rules:**
   - Issues with `panel-review` label: Post design opinion (structured format in
     taxonomy doc), do not open PR.
   - Issues with `judgement:design` or `judgement:contested`: Can proceed to
     implementation once design consensus is reached via:
     - **Phase 1 (current):** At least 2 qualified agents post design opinions
       in structured format, opinions converge, maintainer approves and relabels
       to `judgement:objective`.
     - **Phase 2 (automated):** Once `.github/workflows/agent-panel-review.yml`
       is configured with agent panels, formal workflow kicks in automatically.
   - Always post opinions before implementing from design issues.
   - Maintainer responsibility: Review opinions, relabel to `judgement:objective`
     once consensus is clear.

**Quick-win lane:** filter `label:quick-win label:complexity:trivial label:judgement:objective` for low-risk warmup work.

Migration of existing issues to this taxonomy is tracked in
[`docs/issue-migration-plan.md`](../issue-migration-plan.md).

## Project Overview

`runner-dashboard` is the web UI control surface for the D-sorganization
self-hosted GitHub Actions runner fleet. It provides real-time monitoring,
runner lifecycle control, AI agent dispatch, workflow management, and fleet
orchestration from a single browser tab.

The dashboard runs as a local FastAPI server on port 8321 and serves a
Vite-built React + TypeScript SPA. The frontend bundle is produced by Vite
from `frontend/src/` and served as static assets by the backend.

## Architecture

```
runner-dashboard/
├── backend/            FastAPI server (Python 3.11+)
│   ├── server.py           App wiring + remaining /api/* routes (~2.3k lines; most routes live in routers/)
│   ├── routers/            Extracted FastAPI routers (fleet, queue, maxwell, diagnostics, …)
│   ├── queue_cleanup.py        Stale-queue detection and bulk cancellation
│   │                           (async helpers for /api/queue/stale and /api/queue/purge-stale)
│   ├── agent_remediation.py    AI agent dispatch and remediation logic
│   ├── dispatch_contract.py    Workflow dispatch type contracts
│   ├── machine_registry.py     Multi-node fleet registry
│   ├── machine_registry.yml    Fleet node definitions
│   ├── scheduled_workflows.py  Scheduled workflow inventory
│   ├── deployment_drift.py     Deployment version drift detection
│   ├── local_app_monitoring.py Local process health monitoring
│   ├── usage_monitoring.py     Runner usage metrics
│   ├── workflow_stats.py       Workflow statistics aggregation
│   ├── report_files.py         Report parsing utilities
│   ├── runner_autoscaler.py    Dynamic runner scaling — main loop + public facade
│   ├── autoscaler_config.py    Autoscaler env helpers and threshold constants
│   ├── autoscaler_systemd.py   Autoscaler systemd unit enumeration and control
│   ├── autoscaler_busy.py      Autoscaler 4-strategy busy detection (issue #651)
│   └── autoscaler_sampling.py  Autoscaler resource sampling and scheduler
│                               (Python deps live in repo-root requirements.txt, not backend/)
├── frontend/           Vite-built React + TypeScript SPA
│   ├── index.html          Vite entry HTML (~30 lines, mounts /src/main.tsx)
│   ├── src/                TypeScript + TSX source tree
│   │   ├── main.tsx            Application entry
│   │   ├── shell/              App shell (layout, navigation)
│   │   ├── pages/              Tab implementations
│   │   ├── primitives/         Reusable UI primitives
│   │   ├── design/             Design tokens / theming
│   │   ├── hooks/              React hooks
│   │   └── index.css           Global styles
│   ├── public/             Static assets copied verbatim by Vite
│   ├── manifest.webmanifest    PWA manifest
│   ├── perf-budget.json        Frontend performance budget
│   └── icon.svg                App icon
├── vite.config.ts      Vite build configuration (TypeScript)
├── tsconfig.json       TypeScript compiler config (frontend)
├── tsconfig.node.json  TypeScript config for Vite/node tooling
├── package.json        Frontend npm dependencies and scripts
├── deploy/             Deployment and operations scripts
│   ├── setup.sh            Full machine setup (installs runners, service, etc.)
│   ├── update-deployed.sh  Pull latest and restart service
│   ├── scheduled-dashboard-maintenance.sh  Hourly cron: stale-queue purge,
│   │                           token refresh, log rotation (run via crontab)
│   ├── runner-dashboard.service  systemd unit file
│   ├── runner-autoscaler.service Autoscaler systemd unit
│   ├── runner-scheduler.py     Cron-style runner schedule daemon
│   └── ...                 Other helper scripts
├── config/             Runtime configuration
│   ├── agent_remediation.json  Remediation settings
│   ├── runner-schedule.json    Runner on/off schedule
│   └── usage_sources.json      Usage data source definitions
├── docs/               Documentation
├── start-dashboard.sh  Quick local start script
├── stop-dashboard.sh   Quick local stop script
├── local_apps.json     Local application registry
├── VERSION             Semantic version file
├── SPEC.md             Authoritative specification
└── CLAUDE.md           This file
```

## Dev Commands

### Run locally

```bash
# Quick start (installs deps in venv, starts server on :8321)
./start-dashboard.sh

# Stop
./stop-dashboard.sh

# Manual start (requirements.txt lives at the repo root, not in backend/)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cd backend
python server.py
```

Open http://localhost:8321 in your browser.

### Lint and format

```bash
# Lint Python
ruff check backend/

# Format Python
ruff format backend/

# Auto-fix lint issues
ruff check backend/ --fix
```

### Type check

```bash
pip install mypy types-PyYAML types-requests
mypy backend/ --ignore-missing-imports
```

### Security scan

```bash
pip install bandit
bandit -r backend/ -ll -ii
```

### Tests

```bash
pip install pytest pytest-cov
pytest tests/ -q --tb=short
```

### Pre-commit hooks

```bash
pip install pre-commit
pre-commit install
pre-commit install --hook-type pre-push
pre-commit run --all-files
```

## CI/CD

All PRs run the **CI Standard** workflow (`ci-standard.yml`), which enforces:

- `quality-gate`: ruff lint, ruff format, mypy type check, no placeholders,
  pip-audit (non-blocking)
- `security-scan`: pip-audit on an exact `uv export --frozen` of `uv.lock`
  (the shipped set; `requirements.txt` is a stale snapshot audited only when
  no lock exists)
- `tests`: pytest suite (after quality-gate passes)

PRs also run **Spec Check** (`ci-spec-check.yml`) — if backend source files
change without a SPEC.md update, the check fails. Apply `spec-exempt` label
to bypass.

Agent workflows (the `Jules-*` suite was retired fleet-wide by RM#1483 —
CI remediation now runs through the Claude/Codex providers in
`config/agent_remediation.json`):

- **Agent Redundant PR Closer** — closes duplicate agent PRs by priority
- **Agent Lease Reaper** — sweeps expired coordination leases hourly
- **Agent Fleet Dashboard** — regenerates `docs/fleet-in-flight.md` every 30 min
- **Agent Panel Review** — collects multi-agent opinions on `panel-review` issues
- **Verify Issue Closure** — reopens issues closed without implementation evidence

## Coding Conventions

### Python (backend/)

- Python 3.11+ only. Use `match`/`case`, `X | Y` unions, `datetime.UTC`.
- All public functions must have full type annotations.
- Use `logging` module (via `log = logging.getLogger("dashboard")`). Never `print()`.
- Prefer `pathlib.Path` over `os.path`.
- Keep functions focused. Functions over ~50 lines are candidates for extraction.
- Imports: stdlib → third-party → local, sorted within groups (ruff enforces).
- No wildcard imports (`from module import *`).
- No debug statements (`breakpoint()`, `import pdb`).
- Constants in `UPPER_SNAKE_CASE` at module level.
- FastAPI route handlers should be async where I/O is involved.

### Frontend (frontend/)

- **Vite + React + TypeScript.** Source lives in `frontend/src/`; the
  production bundle is produced by `vite build` and consumed by the
  FastAPI backend as static assets.
- **TypeScript everywhere.** New components are `.tsx`; shared logic and
  hooks are `.ts`. No new plain-JS files.
- **JSX is the norm.** Write components as JSX/TSX; do not hand-roll
  `React.createElement` (the legacy `h()` pattern went with
  `frontend/src/legacy/`, retired in #1345).
- **npm dependencies.** Add packages via `package.json` and lockfile;
  do not introduce ad-hoc CDN `<script>` tags.
- State managed with React hooks (`useState`, `useEffect`, `useCallback`)
  and typed contexts.
- Tabs live as standalone components under `frontend/src/pages/`.
- Styling via CSS modules, the design tokens in `frontend/src/design/`,
  and reusable primitives in `frontend/src/primitives/`.
- The frontend honors the perf budget declared in
  `frontend/perf-budget.json`; CI enforces it via
  `tests/test_frontend_perf_budget.py`.

### General

- Branch names: `feat/`, `fix/`, `chore/`, `docs/` prefixes.
- Commit messages follow Conventional Commits (`feat:`, `fix:`, `chore:`, etc.).
- Update `SPEC.md` when adding or changing documented behavior (via a change
  fragment, see below, not by editing the change log).
- Update `VERSION` (semver) on meaningful releases.

## Change fragments (SPEC / development log / handoff)

Do **not** edit the `SPEC.md` change log, `docs/development/DEVELOPMENT_LOG.md`
or `docs/development/HANDOFF.md` in a PR: every merge made every other open PR
conflict on them. Write one fragment instead:

```bash
python scripts/changes_fragment.py new --issue N --summary "one line"
# live work: add --dl-state in_review --next-step "..." --branch feat/N-x
```

This creates `changes/<issue>-<slug>.md`; `collate-changes.yml` folds it into
the shared files after merge, keyed by the PR number. Put the handoff itself in
the PR body. Transition: until Spec Check accepts a fragment in place of
`SPEC.md` (the separate workflow PR for Repository_Management#1894), a PR that
changes source still adds its one `SPEC.md` row; collation never duplicates it.
Format and rules: [`changes/README.md`](../../changes/README.md)
(Repository_Management#1894). The scripts are vendored from Repository_Management;
re-sync, do not fork.

## Engineering principles (mandatory)

Every PR must demonstrably preserve all of these. They are checked at review:

- **TDD** — failing test first; backend route tests in `tests/api/`,
  frontend behaviour tests in `tests/frontend/`. New feature without a test
  is reverted, not "followed up".
- **DbC (Design by Contract)** — pre/postconditions documented as `assert`
  blocks or pydantic models at every boundary; mandatory on dispatch envelopes
  and any `POST` route. See `backend/dispatch_contract.py` for the pattern.
- **DRY** — if a helper would benefit `Repository_Management` or
  `Maxwell_Daemon`, lift it to `Repository_Management/shared_scripts/` and
  consume from there. Do not fork.
- **LoD (Law of Demeter)** — handlers receive flat, typed payloads. No
  reaching through nested objects across module boundaries.
- **Orthogonality** — tabs are independent: Maxwell tab failing must not
  break the Fleet tab; one `/api/*` 5xx must not cascade into others.
- **Decoupled** — never import from a sibling repo at runtime. All
  cross-repo traffic is HTTP, with versioned contracts at
  `GET /api/version`.
- **Reversible** — every deploy ships a rollback marker. Schema changes are
  two-step (additive ship → removal in next release).
- **Reusable** — payload models defined once and reused across handlers,
  tests, and frontend type generation.

## Safety & Security (CRITICAL)

1. **Secrets Management**:
   - **NEVER** commit API keys, passwords, tokens, or database connection strings.
   - Use `.env` files and `python-dotenv` for secrets.
   - Create `.env.example` templates for required environment variables.
2. **Code Review**:
   - Review all generated code for security vulnerabilities (SQL injection, unsafe file I/O, etc.).
   - Do not accept code you do not understand.
3. **Data Protection**:
   - Do not commit large binary files (>50MB) or personal data.

## Detailed Python Coding Standards

### 1. Code Quality & Style

- **Logging vs. Print**:
  - ❌ **DO NOT** use `print()` statements for application output.
  - ✅ **USE** the `logging` module.
  - _Example_: `logger.info("Processing complete")` instead of `print("Processing complete")`.
- **Imports**:
  - ❌ **NO** wildcard imports (`from module import *`).
  - ✅ **Explicitly** import required classes/functions.
- **Exception Handling**:
  - ❌ **NO** bare `except:` clauses.
  - ✅ **Catch specific exceptions** (e.g., `except ValueError:`) or at least `except Exception:`.
- **Type Hinting**:
  - Use Python type hints for function arguments and return values.

### 2. Testing & TDD (RED, GREEN, REFACTOR)

**MANDATORY**: All new code must follow the Test-Driven Development methodology:

1. **🔴 RED - Write a Failing Test First**
   - Before writing any production code, write a unit test that defines the new functionality or behavior.
   - The test MUST fail initially because the production code has not yet been written.
2. **🟢 GREEN - Make the Test Pass**
   - Write the **minimal** amount of production code necessary to make the failing test pass.
   - The goal is purely to pass the test, not to write perfect or optimized code.
3. **🔵 REFACTOR - Clean Up the Code**
   - Once the test passes, clean up the newly written code (remove duplication, rename variables, extract functions).
   - Ensure all existing tests continue to pass after refactoring.

### 3. Code Design Principles (MANDATORY)

- **DRY — Don't Repeat Yourself**: Any logic block >5 lines appearing in 2+ locations MUST be refactored.
- **Design by Contract (DbC)**: Validate function inputs at API boundaries with explicit precondition checks. Document preconditions, postconditions, and invariants in docstrings.
- **Orthogonality & Decoupling**: No circular imports or tightly coupled modules.
- **No Monolithic Files**: Do not create files exceeding **400 lines**. Files >800 lines are critical violations.
- **Reversibility**: Externalize all configuration to `.env`, config files, or CLI arguments.
- **Function Length**: Max 50 lines, target ≤20. Max 4 parameters, target ≤3.
- **Law of Demeter**: No chained access >2 levels.

## Detailed Web Development Standards (HTML/CSS/JS)

### 1. HTML

- Semantic HTML (`<header>`, `<nav>`, `<main>`, `<footer>`, `<article>`, `<section>`).
- Accessibility: Ensure all `<img>` tags have `alt` attributes. Use ARIA labels where necessary.

### 2. CSS

- Naming Convention: Use BEM (Block Element Modifier) for class names where possible.
- Responsiveness: Design Mobile-First.
- Avoid ID selectors for styling and avoid `!important`.

### 3. JavaScript

- ES6+ features; `const` by default, `let` if reassignment is needed; never `var`.
- Prefer `async/await` over raw Promises/callbacks.
- Always use strict equality `===` and `!==`.

## C++ Coding Standards

- Follow the Google C++ Style Guide (`clang-format`).
- C++11/14/17 features.
- Memory management: Use smart pointers (`std::unique_ptr`, `std::shared_ptr`); avoid raw pointers (`new`/`delete`).
- Use RAII for resource management. Avoid C-style casts.

## System Architecture & Agent Roles

Active agent workflows:

- `Agent-Fleet-Dashboard.yml`: Fleet snapshot (regenerates `docs/fleet-in-flight.md`).
- `Agent-Lease-Reaper.yml`: Coordination lease sweep.
- `Agent-Redundant-PR-Closer.yml`: Duplicate PR closer (`user > maxwell-daemon > claude > codex > jules > local`).
- `agent-panel-review.yml`: Multi-agent design panel.
- `Verify-Issue-Closure.yml`: Closure evidence guard.

## Closing issues (non-negotiable rule)

NEVER close a feature or bug issue without one of:

1. A merged PR that implements the acceptance criteria (use `Closes #N` in the PR body or title), OR
2. An explicit `wontfix`, `roadmap`, `duplicate`, `invalid`, or `not-planned` label.

The **Verify-Issue-Closure** workflow will automatically reopen any issue closed without evidence. Do not work around it.

When implementing an issue:

- Write or update tests FIRST (TDD: red → green → refactor)
- Add Design-by-Contract preconditions/postconditions where it clarifies invariants
- Respect Law of Demeter — don’t reach through three layers
- Don’t duplicate code (DRY)
- Run tests locally before pushing
- If you can’t fully implement, leave the issue open and post a status comment
