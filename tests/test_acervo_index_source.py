"""Index preparation reads complete source batches without changing browsing."""
import json
import unittest
from unittest.mock import patch

from leitor_dados import acervo_browser as browse
from tests import test_acervo_browser as fixtures


class AcervoIndexSourceTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    def test_build_batch_keeps_full_text_past_preview_and_never_changes_source(self):
        before = self.fingerprint()
        page = self.browser.index_batch(limit=3)
        self.assertEqual([r["id"] for r in page["records"]], [1, 2, 3])
        self.assertEqual(page["next_after_id"], 3)
        continued = self.browser.index_batch(after_id=3)
        full = next(row for row in continued["records"] if row["id"] == 4)
        self.assertEqual(full["data"], self.long_text)
        self.assertGreater(len(full["data"]), 8192)
        self.assertNotIn("data_preview", full)
        self.assertFalse(continued["has_more"])
        self.assertEqual(self.fingerprint(), before)

    def test_full_hidden_text_is_excluded_without_losing_its_checkpoint(self):
        hidden = json.dumps({"texto": " " * 10000 + "Legal Entity Data - Basic"})
        self.query("UPDATE registros SET dados=? WHERE id=4", (hidden,))
        page = self.browser.index_batch()
        self.assertEqual([r["id"] for r in page["records"]], [1, 2, 3, 5, 6])
        self.assertEqual(page["skipped_rows"], 1)
        self.assertEqual(page["scanned_rows"], 6)
        self.assertEqual(page["cursor_position"], 6)

    def test_invalid_row_in_a_validated_build_lot_is_an_explicit_gap_only_for_building(self):
        self.query("DELETE FROM registros WHERE id=2")
        before = self.fingerprint()
        page = self.browser.index_batch()
        self.assertEqual([r["id"] for r in page["records"]], [1])
        self.assertEqual(page["skipped_ranges"], [{"from_id": 2, "to_id": 2, "reason": "unreadable"}])
        self.assertEqual(page["next_after_id"], 2)
        self.assertEqual(page["scanned_rows"], 1)
        self.assertEqual(self.fingerprint(), before)
        with self.assertRaises(browse.AcervoBrowserUnavailable):
            self.browser.global_search("FICTITIOUS")

    def test_build_arguments_and_read_deadline_are_explicitly_bounded(self):
        for options in ({"limit": True}, {"limit": 200001}, {"batch_mib": 0}, {"seconds": 301}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.browser.index_batch(**options)
        with patch.object(self.browser, "_scan", return_value={}) as scan:
            self.browser.index_batch(after_id=1, limit=100, batch_mib=8, seconds=60)
            self.assertEqual(scan.call_args.kwargs, {"index_build": True, "row_limit": 100,
                                                     "byte_limit": 8 * 1024**2, "query_seconds": 60})


if __name__ == "__main__":
    unittest.main()
