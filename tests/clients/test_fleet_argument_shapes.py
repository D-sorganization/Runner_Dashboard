"""Local argument shapes. The command builders receive a data-only row factory."""

from typing import Any
from unittest import TestCase

from fleet_barb_seat import _scope
from fleet_exclusion_tools import exclusion_commands
from fleet_friction_tools import friction_commands
from fleet_panel_tools import panel_commands
from fleet_validators import FleetArgumentError


def _fields(
    cli: str, _method: str, _help: str, properties: dict[str, Any] | None = None, **_metadata: object
) -> tuple[str, dict[str, Any]]:
    return cli, properties or {}


class TestFleetArgumentShapes(TestCase):
    def test_scope_trims_outer_whitespace_and_preserves_punctuation(self) -> None:
        self.assertEqual(_scope("  barb:sample_1.a-b  "), "barb:sample_1.a-b")

    def test_scope_length_and_leading_character(self) -> None:
        longest = "barb:" + "x" * 58
        self.assertEqual(_scope(longest), longest)
        for text in (longest + "x", "barb:.sample", "barb:two words"):
            with self.subTest(text=text), self.assertRaises(FleetArgumentError):
                _scope(text)

    def test_list_filters_keep_their_distinct_vocabularies(self) -> None:
        fields = dict(friction_commands(_fields))
        ledger = fields["friction-list"]
        questions = fields["owner-questions-list"]
        self.assertCountEqual(ledger["status"]["enum"], ["open", "in_progress", "waiting", "closed"])
        self.assertCountEqual(questions["status"]["enum"], ["open", "answered", "withdrawn"])
        for row in (ledger, questions):
            limit = row["limit"]
            self.assertEqual(limit["type"], "integer")
            self.assertEqual((limit["minimum"], limit["maximum"]), (1, 1000))

    def test_question_options_are_bounded_strings(self) -> None:
        fields = dict(friction_commands(_fields))["owner-question-ask"]
        options = fields["options"]
        self.assertEqual(options["type"], "array")
        self.assertEqual(options["items"]["type"], "string")
        self.assertEqual(options["maxItems"], 20)
        self.assertEqual(fields["recommended"]["maxLength"], 500)

    def test_exclusion_field_metadata(self) -> None:
        fields = dict(exclusion_commands(_fields))["exclusions add"]
        self.assertEqual(fields["issue"]["type"], "integer")
        self.assertEqual(fields["issue"]["minimum"], 1)
        self.assertEqual(fields["path_glob"]["maxLength"], 200)

    def test_panel_pagination_metadata(self) -> None:
        fields = dict(panel_commands(_fields))["panel-list"]
        limit = fields["limit"]
        self.assertEqual(limit["type"], "integer")
        self.assertEqual((limit["minimum"], limit["maximum"]), (1, 100))
        self.assertEqual(fields["cursor"]["type"], "string")
        self.assertEqual(fields["cursor"]["maxLength"], 200)
