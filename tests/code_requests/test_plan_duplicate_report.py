"""Read-only duplicate summaries built from in-memory search responses."""

from typing import Any
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from code_requests.plan_filing import find_duplicates


class TestPlanDuplicateReport(IsolatedAsyncioTestCase):
    async def test_short_title_produces_no_report_or_lookup(self) -> None:
        fetch = AsyncMock()
        rows = await find_duplicates(fetch, "sample/demo", "UI v2", exclude=set())
        self.assertEqual(rows, [])
        fetch.assert_not_called()

    async def test_empty_responses_produce_no_rows(self) -> None:
        responses: list[Any] = [None, {}, {"items": []}]
        for response in responses:
            with self.subTest(response=response):
                fetch = AsyncMock(return_value=response)
                rows = await find_duplicates(fetch, "sample/demo", "Example report", exclude=set())
                self.assertEqual(rows, [])
                fetch.assert_awaited_once()

    async def test_report_omits_cited_rows_and_keeps_the_remaining_order(self) -> None:
        items = [
            {"number": 18, "title": "Example chart"},
            None,
            {"number": 4, "title": "Already cited"},
            {"number": 7, "title": "Example table"},
        ]
        fetch = AsyncMock(return_value={"items": items})
        rows = await find_duplicates(fetch, "sample/demo", "Example report", exclude={4})
        self.assertEqual(
            rows,
            [
                "#18 Example chart — found by keyword search at filing",
                "#7 Example table — found by keyword search at filing",
            ],
        )
