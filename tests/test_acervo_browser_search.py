"""Literal, bounded source searches preserve examined-ID continuations."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from leitor_dados import acervo_browser as browse
from tests import test_acervo_browser as fixtures


class AcervoBrowserSearchTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    def replace_data(self, record_id, value):
        data = json.dumps(value, ensure_ascii=False)
        self.query("UPDATE registros SET dados=? WHERE id=?", (data, record_id))
        return data

    def test_search_is_scoped_and_matches_literal_keys_and_values_case_insensitively(self):
        before = self.fingerprint()
        result = self.browser.records(1, q="FiCtItIoUs")
        self.assertEqual([row["id"] for row in result["records"]], [1, 2])
        self.assertEqual(result["scanned_rows"], 3)
        self.assertFalse(result["has_more"])
        self.assertEqual(result["query"], "FiCtItIoUs")
        self.assertEqual([row["id"] for row in self.browser.records(1, q="name")["records"]], [1, 2])
        self.assertEqual(self.fingerprint(), before)

    def test_match_after_preview_boundary_is_found_without_returning_whole_record(self):
        full = self.replace_data(4, {"texto": "A" * 12000 + "FICTITIOUS_FAR_FIELD"})
        before = self.fingerprint()
        result = self.browser.records(2, q="far_field")
        self.assertEqual([row["id"] for row in result["records"]], [4])
        record = result["records"][0]
        self.assertEqual(record["data_preview"], full[:browse.PREVIEW_CHARS])
        self.assertTrue(record["text_truncated"])
        self.assertNotIn("FAR_FIELD", record["data_preview"])
        self.assertEqual(self.fingerprint(), before)

    def test_unicode_casefold_preserves_literal_accents_spaces_and_special_characters(self):
        self.replace_data(1, {"cidade": "SÃO PAULO", "label": "Straße", "note": "Literal_%_ ' OR 1=1 --"})
        for text in ("são paulo", "STRASSE", "%", "_", "' OR 1=1 --"):
            with self.subTest(text=text):
                self.assertEqual([row["id"] for row in self.browser.records(1, q=text)["records"]], [1])
        self.assertEqual(self.browser.records(1, q="sao paulo")["records"], [])
        self.assertEqual(self.browser.records(1, q="SÃO  PAULO")["records"], [])

    def test_match_limit_does_not_consume_an_unreturned_lookahead_match(self):
        expected, cursor = [1, 2, 5], 0
        found = []
        for index, record_id in enumerate(expected):
            result = self.browser.records(1, q='"', after_id=cursor, limit=1)
            self.assertEqual([row["id"] for row in result["records"]], [record_id])
            self.assertEqual(result["scanned_rows"], 1)
            found.extend(row["id"] for row in result["records"])
            if index < len(expected) - 1:
                self.assertTrue(result["has_more"])
                self.assertEqual(result["next_after_id"], record_id)
                cursor = result["next_after_id"]
            else:
                self.assertFalse(result["has_more"])
                self.assertIsNone(result["next_after_id"])
        self.assertEqual(found, expected)

    def test_zero_match_window_can_continue_to_a_later_match(self):
        with patch.object(browse, "SEARCH_MAX_ROWS", 2):
            first = self.browser.records(1, q="00001")
            self.assertEqual(first["records"], [])
            self.assertEqual(first["scanned_rows"], 2)
            self.assertTrue(first["scan_limited"])
            self.assertTrue(first["has_more"])
            self.assertEqual(first["next_after_id"], 2)
            last = self.browser.records(1, q="00001", after_id=first["next_after_id"])
        self.assertEqual([row["id"] for row in last["records"]], [5])
        self.assertEqual(last["scanned_rows"], 1)
        self.assertFalse(last["has_more"])

    def test_cursor_follows_last_examined_even_when_last_match_was_earlier(self):
        self.replace_data(1, {"label": "ONLY_TARGET"})
        with patch.object(browse, "SEARCH_MAX_ROWS", 2):
            result = self.browser.records(1, q="ONLY_TARGET")
        self.assertEqual([row["id"] for row in result["records"]], [1])
        self.assertEqual(result["next_after_id"], 2)
        self.assertEqual(result["scanned_rows"], 2)
        self.assertTrue(result["scan_limited"])
        last = self.browser.records(1, q="ONLY_TARGET", after_id=2)
        self.assertEqual(last["records"], [])
        self.assertFalse(last["has_more"])

    def test_byte_budget_counts_utf8_and_allows_one_large_row_without_stalling(self):
        data = self.replace_data(3, {"texto": "é" * 20})
        with patch.object(browse, "SEARCH_MAX_INPUT_BYTES", len(data.encode("utf-8"))):
            first = self.browser.records(2, q="ABSENT")
        self.assertEqual(first["scanned_rows"], 1)
        self.assertEqual(first["next_after_id"], 3)
        self.assertTrue(first["scan_limited"])
        with patch.object(browse, "SEARCH_MAX_INPUT_BYTES", 1):
            last = self.browser.records(2, q="ABSENT", after_id=3)
        self.assertEqual(last["scanned_rows"], 1)
        self.assertEqual(last["records"], [])
        self.assertFalse(last["has_more"])
        self.assertFalse(last["scan_limited"])

    def test_interval_budget_has_a_progressing_continuation(self):
        with patch.object(browse, "MAX_LOTS", 1):
            first = self.browser.records(1, q="ABSENT")
        self.assertEqual(first["scanned_rows"], 2)
        self.assertEqual(first["next_after_id"], 2)
        self.assertTrue(first["scan_limited"])
        last = self.browser.records(1, q="ABSENT", after_id=2)
        self.assertEqual(last["scanned_rows"], 1)
        self.assertFalse(last["has_more"])

    def test_binary_payload_and_record_metadata_are_not_searched(self):
        self.assertEqual(self.browser.records(3, q="ZZZZ")["records"], [])
        self.assertEqual(self.browser.records(1, q="table-A.csv")["records"], [])
        self.assertEqual(self.browser.records(1, q="registro")["records"], [])
        self.assertEqual(self.browser.records(3, q="offset")["records"][0]["id"], 6)

    def test_missing_or_foreign_nonmatching_row_is_not_silently_hidden(self):
        self.query("DELETE FROM registros WHERE id=2")
        with self.assertRaises(browse.AcervoBrowserUnavailable):
            self.browser.records(1, q="00001")
        self.assertEqual([row["id"] for row in self.browser.records(2, q="FICTITIOUS")["records"]], [3])

    def test_foreign_nonmatching_rows_cannot_be_hidden_by_search_filter(self):
        self.query("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(1,3,3,1,'{}')")
        with self.assertRaises(browse.AcervoBrowserUnavailable):
            self.browser.records(1, q="ABSENT")

    def test_real_corrupt_page_raises_read_error_while_sources_stay_available(self):
        page = self.query("SELECT rootpage FROM sqlite_schema WHERE name='registros'")[0][0]
        size = self.query("PRAGMA page_size")[0][0]
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
        before = self.fingerprint()
        self.assertEqual(len(self.browser.sources()["sources"]), 3)
        with self.assertRaises(browse.AcervoBrowserUnavailable):
            self.browser.records(1, q="ABSENT")
        self.assertEqual(self.fingerprint(), before)

    def test_search_queries_use_pk_ranges_without_offsets_patterns_indexes_or_full_counts(self):
        before = self.fingerprint()
        indexes = self.query("SELECT name FROM sqlite_schema WHERE type='index'")
        statements = []
        original = sqlite3.connect

        def connect(*args, **options):
            connection = original(*args, **options)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(browse.sqlite3, "connect", side_effect=connect):
            self.browser.records(1, q="PRIVATE_QUERY_STRING")
        queries = [sql for sql in statements if "FROM registros" in sql]
        self.assertTrue(queries)
        for sql in queries:
            for forbidden in ("OFFSET", "LIKE", "COUNT(", "PRIVATE_QUERY_STRING", "CREATE"):
                self.assertNotIn(forbidden, sql.upper())
            self.assertIn("id>=", sql)
            self.assertIn("id<=", sql)
            plan = " ".join(str(row[-1]) for row in self.query("EXPLAIN QUERY PLAN " + sql))
            self.assertIn("SEARCH registros USING INTEGER PRIMARY KEY", plan)
        self.assertEqual(indexes, self.query("SELECT name FROM sqlite_schema WHERE type='index'"))
        self.assertEqual(self.fingerprint(), before)

    def test_empty_query_preserves_existing_browse_contract_and_invalid_queries_are_rejected(self):
        self.assertEqual(self.browser.records(1), self.browser.records(1, q=" \t "))
        for q in (None, True, [], "X" * 257, "\0"):
            with self.subTest(q=q), self.assertRaises(ValueError):
                self.browser.records(1, q=q)
        with self.assertRaises(browse.AcervoSourceNotFound):
            self.browser.records(99, q="anything")

    def test_time_budget_with_no_progress_is_an_error_not_a_repeating_empty_page(self):
        with patch.object(browse, "SEARCH_DEADLINE_MARGIN", browse.QUERY_SECONDS + 1):
            with self.assertRaises(browse.AcervoBrowserTimeout):
                self.browser.records(1, q="FICTITIOUS")

    def test_soft_time_budget_returns_examined_progress_before_connection_deadline(self):
        clock = [0.0]
        original = sqlite3.connect

        class TimedCursor(sqlite3.Cursor):
            def fetchone(self):
                row = super().fetchone()
                if row is not None:
                    clock[0] = browse.QUERY_SECONDS - browse.SEARCH_DEADLINE_MARGIN / 2
                return row

        class TimedConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                cursor = self.cursor(factory=TimedCursor if "FROM registros" in sql else sqlite3.Cursor)
                return cursor.execute(sql, parameters)

        def connect(*args, **options):
            return original(*args, **options, factory=TimedConnection)

        with patch.object(browse.sqlite3, "connect", side_effect=connect), \
                patch.object(browse.time, "monotonic", side_effect=lambda: clock[0]):
            result = self.browser.records(1, q="FICTITIOUS")
        self.assertEqual([row["id"] for row in result["records"]], [1])
        self.assertEqual(result["scanned_rows"], 1)
        self.assertEqual(result["next_after_id"], 1)
        self.assertTrue(result["has_more"])
        self.assertTrue(result["scan_limited"])
        continued = self.browser.records(1, q="FICTITIOUS", after_id=1)
        self.assertEqual([row["id"] for row in continued["records"]], [2])


if __name__ == "__main__":
    unittest.main()
