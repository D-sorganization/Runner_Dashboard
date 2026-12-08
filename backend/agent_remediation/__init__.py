"""agent_remediation package — re-exports for backwards compatibility (issue #361).

The original agent_remediation.py has been split into three submodules:
  - providers.py  — external provider registry and availability probing
  - policy.py     — policy model, loading, saving, and workflow classification
  - planner.py    — dispatch planning, prompt generation, workflow health

All public names are re-exported here so existing imports continue to work:
  import agent_remediation
  from agent_remediation import plan_dispatch, load_policy, ...
"""

from __future__ import annotations

from .planner import (
    DispatchDecision,
    WorkflowHealthEntry,
    WorkflowHealthReport,
    inspect_jules_workflows,
    inspect_remediation_workflows,
    plan_dispatch,
    provider_prompt,
    sanitize_for_prompt,
)
from .policy import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_PROVIDER_ORDER,
    DEFAULT_WORKFLOW_TYPE_RULES,
    LEGACY_WORKFLOW_PATTERNS,
    PROMPT_UNTRUSTED_SYSTEM_INSTRUCTION,
    RETIRED_WORKFLOW_PATTERNS,
    RUNNER_STATE_MATCH_TERMS,
    SCHEMA_VERSION,
    AttemptRecord,
    FailureContext,
    RemediationPolicy,
    WorkflowTypeRule,
    build_failure_fingerprint,
    classify_workflow_type,
    is_runner_state_failure,
    load_policy,
    save_policy,
)
from .policy_attempts import _attempts_for_fingerprint, _attempts_for_provider
from .provider_registry import (
    LOCAL_OLLAMA_EMBEDDING_MODELS,
    PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS,
    PROVIDER_REGISTRY,
    PROVIDER_REGISTRY_SCHEMA_VERSION,
    ProviderEntry,
    by_dashboard_id,
    private_ok_for,
)
from .providers import (
    PROVIDERS,
    AgentProvider,
    ProviderAvailability,
    probe_provider_availability,
)

__all__ = [
    # providers
    "AgentProvider",
    "ProviderAvailability",
    "PROVIDERS",
    "PROVIDER_REGISTRY",
    "PROVIDER_REGISTRY_SCHEMA_VERSION",
    "PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS",
    "LOCAL_OLLAMA_EMBEDDING_MODELS",
    "ProviderEntry",
    "by_dashboard_id",
    "private_ok_for",
    "probe_provider_availability",
    # policy
    "SCHEMA_VERSION",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_PROVIDER_ORDER",
    "DEFAULT_WORKFLOW_TYPE_RULES",
    "LEGACY_WORKFLOW_PATTERNS",
    "RETIRED_WORKFLOW_PATTERNS",
    "PROMPT_UNTRUSTED_SYSTEM_INSTRUCTION",
    "AttemptRecord",
    "FailureContext",
    "RemediationPolicy",
    "WorkflowTypeRule",
    "load_policy",
    "save_policy",
    "classify_workflow_type",
    "is_runner_state_failure",
    "RUNNER_STATE_MATCH_TERMS",
    "build_failure_fingerprint",
    "_attempts_for_fingerprint",
    "_attempts_for_provider",
    # planner
    "DispatchDecision",
    "WorkflowHealthEntry",
    "WorkflowHealthReport",
    "sanitize_for_prompt",
    "provider_prompt",
    "plan_dispatch",
    "inspect_jules_workflows",
    "inspect_remediation_workflows",
]
