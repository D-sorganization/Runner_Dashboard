"""Census data and empty read results only. No service or planner is needed."""

from sqlite3 import Connection
from unittest import TestCase
from unittest.mock import Mock

from coordination.refill_observations import RefillCensus, current_inventory


class TestObservationReports(TestCase):
    def test_complete_empty_census_serializes_as_an_empty_list(self) -> None:
        data = {"observed_at": 12.5, "complete": True, "e2e_eligible": False, "slots": []}
        census = RefillCensus.model_validate(data)
        self.assertEqual(census.model_dump(mode="json"), data)

    def test_slot_report_preserves_absent_optional_fields_as_null(self) -> None:
        row = {"host": "  sample  ", "lane_id": "  row-1 ", "kind": "example"}
        census = RefillCensus.model_validate(
            {"observed_at": 12.5, "complete": True, "e2e_eligible": False, "slots": [row]}
        )
        self.assertEqual(
            census.model_dump(mode="json")["slots"],
            [
                {
                    "host": "sample",
                    "lane_id": "row-1",
                    "kind": "example",
                    "accepts_e2e": False,
                    "run_id": None,
                    "starting_at": None,
                }
            ],
        )

    def test_absent_or_future_observation_yields_no_inventory(self) -> None:
        for result in (None, (13.0, "unused")):
            with self.subTest(result=result):
                db = Mock(spec=Connection)
                db.execute.return_value.fetchone.return_value = result
                self.assertEqual(current_inventory(db, now=12.5), {})
                db.execute.assert_called_once()
                statement = db.execute.call_args.args[0]
                self.assertEqual(statement.split(maxsplit=1)[0].upper(), "SELECT")
