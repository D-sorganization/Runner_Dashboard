# Branch Protection — `main`

This document records the branch-protection contract for the `main` branch
of `runner-dashboard`. It is the policy companion to
[`.github/CODEOWNERS`](../.github/CODEOWNERS) and satisfies acceptance
criterion #2 of issue [#399](https://github.com/D-sorganization/Runner_Dashboard/issues/399).

## Required status checks and merge queue

This table is generated, not hand-maintained: it joins
[`config/required_status_checks_policy.json`](../config/required_status_checks_policy.json)
(the declared source of truth for merge protection) to the workflow files under
[`.github/workflows/`](../.github/workflows/). Every row reports a status on a pull
request targeting `main`.

- `blocking` — required by branch protection or the merge-queue ruleset; a
  failed or missing result blocks the merge.
- `report-only` — an advisory job that can never fail the run, so it never
  blocks a merge.

<!-- BEGIN GENERATED: gate-status -->

| Gate                                  | Source workflow                       | Job                         | Kind        |
| ------------------------------------- | ------------------------------------- | --------------------------- | ----------- |
| `frontend-required`                   | `frontend-tests.yml`                  | `frontend-required`         | blocking    |
| `quality-gate`                        | `ci-standard.yml`                     | `quality-gate`              | blocking    |
| `tests`                               | `ci-standard.yml`                     | `tests-required`            | blocking    |
| `guard`                               | `anti-phantom-merge.yml`              | `guard`                     | blocking    |
| `TypeScript typecheck (tsc)`          | `frontend-tests.yml`                  | `typecheck`                 | blocking    |
| `detect-secrets (baseline diff)`      | `ci-secrets.yml`                      | `detect-secrets`            | blocking    |
| `api-contract-regeneration`           | `api-contract-regeneration.yml`       | `api-contract-regeneration` | blocking    |
| `Adversarial redaction gate fixtures` | `ci-private-roles-redaction-gate.yml` | `redaction-gate`            | blocking    |
| `comment`                             | `reusable-pr-cap.yml`                 | `comment`                   | report-only |

<!-- END GENERATED: gate-status -->

Regenerate with `python -m scripts.render_gate_status_table --write`;
`python -m scripts.render_gate_status_table --check` fails when this block drifts
from the policy or the workflows. Do not edit the table by hand (issue #5388:
the hand-maintained list here had drifted to four of the policy's eight checks).
The full generated gate-status view (blocking, intended-not-enforced, and
report-only workflows) lives in [`docs/ci-gate-status.md`](ci-gate-status.md);
regenerate it with `python scripts/ci/generate_ci_gate_status.py --write`.

Branches are **not** required to be up to date before merging: the merge queue
re-tests every queued pull request against the latest `main`, so
`config/required_status_checks_policy.json` sets
`require_branches_up_to_date: false` with `merge_queue.required: true`.

## Required reviewers (CODEOWNERS enforcement)

"Require a pull request before merging" with **"Require review from Code
Owners"** must be enabled. This makes the entries in `.github/CODEOWNERS`
mandatory reviewers for any PR that touches the matching paths:

- `/backend/security.py` — `@D-sorganization/security-reviewers`
- `/backend/auth_webauthn.py` — `@D-sorganization/security-reviewers`
- `/backend/dispatch_contract.py` — `@D-sorganization/security-reviewers`
  and `@D-sorganization/maintainers`
- `/backend/middleware.py` — `@D-sorganization/security-reviewers`
- `/backend/identity.py` — `@D-sorganization/security-reviewers`
- `/deploy/` — `@D-sorganization/maintainers`
- `/.github/workflows/` — `@D-sorganization/maintainers`
- `/docs/adr/` — `@D-sorganization/maintainers`
- `/SPEC.md` — `@D-sorganization/maintainers`

At least **one** approving review is required, and stale approvals must be
dismissed when new commits are pushed.

## History and merge hygiene

- **Linear history required** — merge commits are disallowed; PRs must be
  merged via squash or rebase.
- **No force pushes to `main`** — `Allow force pushes` must be disabled for
  everyone, including administrators.
- **No deletions** — `Allow deletions` must be disabled.
- **Auto-delete head branches after merge** must be enabled at the
  repository level so feature branches do not accumulate.
- **Conversation resolution required** — all review threads must be resolved
  before merge.

## Administrators

`Do not allow bypassing the above settings` should be enabled so that
administrators are bound by the same protections; emergencies are handled
via temporary policy lift, not silent bypass.

## CI enforcement of CODEOWNERS validity

The `quality-gate` job in `.github/workflows/ci-standard.yml` runs a
`CODEOWNERS validity` step that fails the build if `.github/CODEOWNERS` is
empty or contains no GitHub team/handle references matching
`@[A-Za-z0-9-]+(/[A-Za-z0-9-]+)?`. This satisfies acceptance criterion #3
of issue #399 and prevents accidental clobbering of the file.
