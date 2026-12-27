"""Issue and PR numbers shared by operator claims and job-board fences."""

MAX_ISSUE_NUMBER = 2**63 - 1  # SQLite INTEGER is signed.


def require_issue_number(value: object) -> int:
    """Reject invalid keys before binding them. Coercion could select another job."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_ISSUE_NUMBER:
        raise ValueError("issue must be a positive integer that fits in SQLite")
    return value
