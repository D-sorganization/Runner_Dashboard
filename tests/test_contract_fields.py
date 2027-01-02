"""Contract tests for the shared record-field validators (issue #941)."""

from __future__ import annotations

import pytest
from contract_fields import require_nonempty_str


def test_require_nonempty_str_strips_and_returns_text() -> None:
    assert require_nonempty_str("  provider-x ", "provider") == "provider-x"


@pytest.mark.parametrize("bad", [None, "", "   ", 3, True, ["x"], {"a": 1}])
def test_require_nonempty_str_rejects_missing_or_blank_values(bad: object) -> None:
    with pytest.raises(ValueError, match="provider must be a non-empty string"):
        require_nonempty_str(bad, "provider")
