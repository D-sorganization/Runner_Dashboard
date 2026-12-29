"""Valid-comment fixture for the diff-only ERA001 gate (#5385).

Every comment below is explanatory prose or a rationale a reviewer needs, so
``ERA001`` must NOT flag any of it. The gate's tests copy this file into a
temporary repository as newly added lines.
"""

RETRY_LIMIT = 3

# The retry limit stays below four because the upstream API returns 429 for
# more than three consecutive attempts within one minute.
#
# Rationale: this mirrors the scheduler's own backoff window.

# Eq: y = m * x + b (kept as a plain-text formula, not code)
