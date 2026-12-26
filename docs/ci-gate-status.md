# CI Gate Status

Generated from executable workflow and ruleset configuration (`.github/workflows/*.yml`, `config/required_status_checks_policy.json`, `config/repository_rulesets/required-status-checks-supplement.json`, and `config/ci_gate_rules.json`).

Do not edit between the generated markers by hand. Regenerate with:

```bash
python scripts/ci/generate_ci_gate_status.py --write
```

<!-- BEGIN GENERATED: ci-gate-status -->

## Merge Policy Summary (`main`)

- **Merge queue required:** `true` (`SQUASH`, grouping `ALLGREEN`)
- **Require branches up to date before merging:** `false`
- **Blocking required checks:** `3`
- **Intended but not currently enforced:** `5`
- **Non-blocking / report-only PR workflows:** `16`

## Blocking Required Status Checks

| Check Context       | Workflow                                                  | Job ID              | PR / Queue Events             | Status   | Source                                                         |
| ------------------- | --------------------------------------------------------- | ------------------- | ----------------------------- | -------- | -------------------------------------------------------------- |
| `frontend-required` | `Frontend Tests` (`.github/workflows/frontend-tests.yml`) | `frontend-required` | `pull_request`, `merge_group` | blocking | repo ruleset 24444089 (required status checks supplement)      |
| `quality-gate`      | `CI Standard` (`.github/workflows/ci-standard.yml`)       | `quality-gate`      | `pull_request`, `merge_group` | blocking | classic branch protection + org ruleset Repository_Protections |
| `tests`             | `CI Standard` (`.github/workflows/ci-standard.yml`)       | `tests-required`    | `pull_request`, `merge_group` | blocking | classic branch protection                                      |

## Intended Required Checks (Not Currently Enforced)

| Check Context                         | Workflow                                                                                 | Job ID                      | PR / Queue Events                                    | Status                | Source                   |
| ------------------------------------- | ---------------------------------------------------------------------------------------- | --------------------------- | ---------------------------------------------------- | --------------------- | ------------------------ |
| `Adversarial redaction gate fixtures` | `Private roles redaction gate` (`.github/workflows/ci-private-roles-redaction-gate.yml`) | `redaction-gate`            | `pull_request`, `merge_group`                        | intended-not-enforced | not in enforced snapshot |
| `api-contract-regeneration`           | `API Contract Regeneration` (`.github/workflows/api-contract-regeneration.yml`)          | `api-contract-regeneration` | `pull_request`, `merge_group`                        | intended-not-enforced | not in enforced snapshot |
| `detect-secrets (baseline diff)`      | `CI Secrets` (`.github/workflows/ci-secrets.yml`)                                        | `detect-secrets`            | `pull_request`, `merge_group`                        | intended-not-enforced | not in enforced snapshot |
| `guard`                               | `Anti-Phantom Merge Guard` (`.github/workflows/anti-phantom-merge.yml`)                  | `guard`                     | `pull_request`, `pull_request_target`, `merge_group` | intended-not-enforced | not in enforced snapshot |
| `TypeScript typecheck (tsc)`          | `Frontend Tests` (`.github/workflows/frontend-tests.yml`)                                | `typecheck`                 | `pull_request`, `merge_group`                        | intended-not-enforced | not in enforced snapshot |

## Non-Blocking / Report-Only PR Workflows

| Workflow                                      | File                                              | PR / Queue Events             | Status      | Notes                                     |
| --------------------------------------------- | ------------------------------------------------- | ----------------------------- | ----------- | ----------------------------------------- |
| `Agent Redundant PR Closer`                   | `.github/workflows/Agent-Redundant-PR-Closer.yml` | `pull_request`                | report-only | not in required_status_checks_policy.json |
| `Architecture Map Contract`                   | `.github/workflows/architecture-map-contract.yml` | `pull_request`                | report-only | not in required_status_checks_policy.json |
| `Node auto-deploy regression`                 | `.github/workflows/ci-auto-deploy-regression.yml` | `pull_request`, `merge_group` | report-only | not in required_status_checks_policy.json |
| `Spec Check`                                  | `.github/workflows/ci-spec-check.yml`             | `pull_request`                | report-only | not in required_status_checks_policy.json |
| `Standalone Smoke (no Repository_Management)` | `.github/workflows/ci-standalone-smoke.yml`       | `pull_request`, `merge_group` | report-only | not in required_status_checks_policy.json |
| `Codex Review Request`                        | `.github/workflows/codex-review-request.yml`      | `pull_request`                | report-only | not in required_status_checks_policy.json |
| `Dependabot Auto-Merge`                       | `.github/workflows/dependabot-auto-merge.yml`     | `pull_request_target`         | report-only | not in required_status_checks_policy.json |
| `Docker Build & Trivy Scan`                   | `.github/workflows/docker-build.yml`              | `pull_request`, `merge_group` | report-only | not in required_status_checks_policy.json |
| `Lint Workflow Files`                         | `.github/workflows/lint-workflow-files.yml`       | `pull_request`                | report-only | not in required_status_checks_policy.json |
| `Local-Only Workflow Runner Guard`            | `.github/workflows/local-only-runner-guard.yml`   | `pull_request`                | report-only | not in required_status_checks_policy.json |
| `Noreply Identity Check`                      | `.github/workflows/noreply-identity-check.yml`    | `pull_request`, `merge_group` | report-only | not in required_status_checks_policy.json |
| `PR Body Lint`                                | `.github/workflows/pr-body-lint.yml`              | `pull_request`                | report-only | not in required_status_checks_policy.json |
| `PR Cap Warning`                              | `.github/workflows/pr-cap.yml`                    | `pull_request_target`         | report-only | not in required_status_checks_policy.json |
| `Priority Expedite Guard`                     | `.github/workflows/priority-expedite-guard.yml`   | `pull_request`                | report-only | not in required_status_checks_policy.json |
| `Publish Guard`                               | `.github/workflows/publish-guard.yml`             | `pull_request`, `merge_group` | report-only | not in required_status_checks_policy.json |
| `rd-barb Hold Integrity`                      | `.github/workflows/rd-barb-hold-integrity.yml`    | `pull_request`                | report-only | not in required_status_checks_policy.json |

## Configurable Guardrail Rules (`config/ci_gate_rules.json`)

| Rule ID                | Mode          | Tracking Issue | Description                                                                              |
| ---------------------- | ------------- | -------------- | ---------------------------------------------------------------------------------------- |
| `ci_gate_status_drift` | `report-only` | #5388          | Verify docs/ci-gate-status.md matches generated output from workflow and ruleset config. |

<!-- END GENERATED: ci-gate-status -->
