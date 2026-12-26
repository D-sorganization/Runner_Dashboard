# Branch Protection — `main`

This document records the branch-protection contract for the `main` branch
of `runner-dashboard`. It is the policy companion to
[`.github/CODEOWNERS`](../.github/CODEOWNERS) and satisfies acceptance
criterion #2 of issue [#399](https://github.com/D-sorganization/Runner_Dashboard/issues/399).

## Required status checks and merge queue

The canonical list of blocking required status checks, non-blocking/report-only
PR workflows, and merge-queue settings (including `require_branches_up_to_date`)
is generated directly from `.github/workflows/*.yml`,
`config/required_status_checks_policy.json`, and
`config/repository_rulesets/required-status-checks-supplement.json` in
[`docs/ci-gate-status.md`](ci-gate-status.md).

Do not duplicate required-check names here; regenerate `docs/ci-gate-status.md`
with `python scripts/ci/generate_ci_gate_status.py --write`.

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
