"""The display catalog is data. No repository or label operations are needed."""

from unittest import TestCase

from code_requests.model import CodeRequestState

from scripts.ensure_code_request_labels import LABELS


class TestCodeRequestLabelCatalog(TestCase):
    def test_one_base_label_and_one_label_per_state(self) -> None:
        expected = ["code-request", *(f"code-request:{state.value}" for state in CodeRequestState)]
        self.assertCountEqual([name for name, _, _ in LABELS], expected)

    def test_colors_and_descriptions_are_display_ready(self) -> None:
        for name, color, description in LABELS:
            with self.subTest(label=name):
                self.assertRegex(color, r"^[0-9a-fA-F]{6}\Z")
                self.assertTrue(description.strip())
                self.assertEqual(description.splitlines(), [description])
