---
issue: 5085
summary: "skip quota-cooled providers in code-reviewer chain and rank independent reviewers ahead of codex; pin libc6/libc-bin past the Docker Trivy CVE"
branch: "qwen/5085-code-reviewer-quota-routing"
paths: "backend/staff/role_provider_chains.py backend/staff/review.py tests/unit/test_role_provider_chains.py tests/unit/test_staff_review_runtime.py tests/test_deploy_hardening.py Dockerfile"
---
