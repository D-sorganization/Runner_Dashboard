"""Parse synthetic records in memory, independent of repositories or hooks."""

from unittest import TestCase

from scripts.pre_push_scope import parse_push_refs


class TestPushRefRecords(TestCase):
    def test_incomplete_records_do_not_consume_fields_from_the_next_record(self) -> None:
        records = iter(["\n", "first a remote\n", "\tsecond  b\tother c  \r\n", "third d last e\n"])
        refs = parse_push_refs(records)
        self.assertEqual(
            [(ref.local_ref, ref.local_sha, ref.remote_ref, ref.remote_sha) for ref in refs],
            [("second", "b", "other", "c"), ("third", "d", "last", "e")],
        )

    def test_empty_or_whitespace_only_input_has_no_records(self) -> None:
        self.assertEqual(parse_push_refs(iter(())), [])
        self.assertEqual(parse_push_refs(["", "  \t", "\r\n"]), [])
