---
issue: 5314
summary: "Runner provisioning writes and verifies the fleet gate token file so the CI consistency gate stops failing closed with fleet_api_error:http_401"
dl_state: "in_review"
next_step: "Reconcile CI at the PR head; arm happens outside this lane"
branch: "e2e-5314-fleet-token-provisioning"
paths: "deploy/provision-runner-fleet-token.sh,deploy/install-runner-maintenance.sh,deploy/deploy-check.sh,tests/deploy/test_provision_runner_fleet_token.py,docs/agents/connect.md"
---
