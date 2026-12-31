"""A panel position belongs to the last POSITION line, even when it is blank."""

from __future__ import annotations

import pytest
from staff.panel_prompts import parse_stance


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("STANCE: agree\nPOSITION:\n\n## Notes", ("agree", None)),
        ("POSITION: \nSTANCE: agree", ("agree", None)),
        ("STANCE: disagree\nPOSITION: Earlier\nPOSITION:", ("disagree", None)),
        ("STANCE: agree\r\n**POSITION:**\t\r\nNotes", ("agree", None)),
        ("STANCE: agree\nPOSITION:\u00a0\n## Notes", ("agree", None)),
        ("STANCE: agree\nPOSITION:\u2028## Notes", ("agree", None)),
        ("STANCE: agree\n\u00a0**POSITION:**\u00a0Keep it.", ("agree", "Keep it.")),
        ("STANCE: partly\nPOSITION:\n> **POSITION:**\tRevised.\r\nNotes", ("partly", "Revised.")),
    ],
)
def test_position_stays_on_its_own_line(text: str, expected: tuple[str, str | None]) -> None:
    assert parse_stance(text) == expected
