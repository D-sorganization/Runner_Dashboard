---
issue: 5540
summary: "Register gpt-6.3-astra and claude-sonnet-5-6 in staff model validation, provider registry, and default model catalog"
paths: "backend/staff/model_tiers.py, backend/agent_remediation/provider_registry.py, backend/model_catalog.py, tests/unit/test_staff_model_tiers_core.py, tests/api/test_model_catalog.py"
---

Add `gpt-6.3-astra` (codex) and `claude-sonnet-5-6` (claude) to the staff model-tier allowlist, canonical provider registry, and default seed model catalog.
