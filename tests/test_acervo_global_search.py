"""Global readonly windows cover all sources without exposing auxiliary rows."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

from leitor_dados import acervo_browser as browse
from tests import test_acervo_browser as fixtures


class AcervoGlobalSearchTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    def add_auxiliary_rows(self):
        data = [
            {"texto": ""}, {"texto": " Legal Entity Data - Basic "}, {"texto": "\u2014 \u00b7 \u2014"},
            {"texto": "01 - Dados de Pessoa F\u00edsica - B\u00e1sico"}, {"texto": "VISIBLE_RESULT 123"},
            {"texto": "Legal Entity Data - Basic", "extra": "VISIBLE_RESULT"},
        ]
        for record_id, value in enumerate(data, 7):
            self.query("INSERT INTO registros VALUES(?,?,?,?,?,?,?)",
                       (record_id, 2, record_id - 4, "", "texto", json.dumps(value, ensure_ascii=False), None))
        self.query("UPDATE fontes SET linhas=8 WHERE id=2")
        self.query("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(2,7,12,6,'{}')")
        self.query("INSERT INTO registros VALUES(13,1,4,'','texto',?,NULL)",
                   (json.dumps({"texto": " " * 10000 + "Legal Entity Data - Basic"}),))
        self.query("UPDATE fontes SET linhas=4 WHERE id=1")
        self.query("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(1,13,13,1,'{}')")

    @staticmethod
    def sqlite_error(code):
        error = sqlite3.DatabaseError("FICTITIOUS PRIVATE SQLITE ERROR")
        error.sqlite_errorcode = code
        return error

    @contextmanager
    def record_fault(self, code, *, after_rows=0, close_code=None):
        original = sqlite3.connect
        make_error = self.sqlite_error

        class FaultCursor(sqlite3.Cursor):
            seen = 0

            def fetchone(self):
                if self.seen >= after_rows:
                    raise make_error(code)
                row = super().fetchone()
                self.seen += 1
                return row

            def close(self):
                super().close()
                if close_code is not None:
                    raise make_error(close_code)

        class FaultConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                faulty = "FROM registros" in sql and parameters[0] == 1
                cursor = self.cursor(factory=FaultCursor if faulty else sqlite3.Cursor)
                return cursor.execute(sql, parameters)

        def connect(*args, **options):
            return original(*args, **options, factory=FaultConnection)

        with patch.object(browse.sqlite3, "connect", side_effect=connect):
            yield

    def test_global_search_finds_multiple_sources_and_returns_their_metadata(self):
        before = self.fingerprint()
        result = self.browser.global_search("FiCtItIoUs")
        self.assertEqual([record["id"] for record in result["records"]], [1, 2, 3])
        self.assertEqual([record["source"]["id"] for record in result["records"]], [1, 1, 2])
        self.assertEqual(result["records"][-1]["source"]["path"], "notes_%_fictitious.txt")
        self.assertEqual(result["query"], "FiCtItIoUs")
        self.assertEqual((result["scanned_rows"], result["last_examined"], result["cursor_position"]), (6, 6, 6))
        self.assertEqual((result["total_records"], result["upper_id"]), (6, 6))
        self.assertFalse(result["has_more"])
        self.assertEqual(result["skipped_ranges"], [])
        self.assertEqual(self.fingerprint(), before)

    def test_global_pagination_does_not_drop_a_matching_lookahead_row(self):
        ids, cursor = [], 0
        while True:
            result = self.browser.global_search('"', after_id=cursor, limit=2)
            ids.extend(record["id"] for record in result["records"])
            if not result["has_more"]:
                break
            self.assertGreater(result["next_after_id"], cursor)
            cursor = result["next_after_id"]
        self.assertEqual(ids, [1, 2, 3, 4, 5, 6])

    def test_global_zero_match_window_continues_automatically_across_source_boundaries(self):
        cursor, scanned, ids = 0, 0, []
        with patch.object(browse, "GLOBAL_SEARCH_MAX_ROWS", 2):
            while True:
                result = self.browser.global_search("00001", after_id=cursor)
                scanned += result["scanned_rows"]
                ids.extend(record["id"] for record in result["records"])
                if not result["has_more"]:
                    break
                self.assertTrue(result["scan_limited"])
                self.assertGreater(result["next_after_id"], cursor)
                cursor = result["next_after_id"]
        self.assertEqual(ids, [5])
        self.assertEqual(scanned, 6)

    def test_global_budget_is_larger_and_independent_of_source_budget(self):
        self.assertEqual(browse.GLOBAL_SEARCH_MAX_ROWS, 20000)
        with patch.object(browse, "SEARCH_MAX_ROWS", 1):
            self.assertEqual(self.browser.global_search("ABSENT")["scanned_rows"], 6)
            self.assertEqual(self.browser.records(1, q="ABSENT")["scanned_rows"], 1)

    def test_auxiliary_rows_are_excluded_on_every_server_records_path_before_matching(self):
        self.add_auxiliary_rows()
        before = self.fingerprint()
        global_result = self.browser.global_search("Legal Entity")
        self.assertEqual([record["id"] for record in global_result["records"]], [12])
        self.assertEqual(global_result["skipped_rows"], 5)
        self.assertEqual(global_result["scanned_rows"], 13)
        self.assertEqual([record["id"] for record in self.browser.records(2, limit=50)["records"]], [3, 4, 11, 12])
        self.assertEqual([record["id"] for record in self.browser.records(2, q="Legal Entity")["records"]], [12])
        source_result = self.browser.records(1, q="Legal Entity")
        self.assertEqual(source_result["records"], [])
        self.assertEqual(source_result["skipped_rows"], 1)
        self.assertEqual(self.fingerprint(), before)
        self.assertEqual(self.query("SELECT SUM(linhas) FROM fontes"), [(13,)])

    def test_hidden_rows_advance_cursor_but_never_consume_visible_match_limit(self):
        self.add_auxiliary_rows()
        result = self.browser.global_search("VISIBLE_RESULT", after_id=6, limit=1)
        self.assertEqual([record["id"] for record in result["records"]], [11])
        self.assertEqual(result["skipped_rows"], 4)
        self.assertEqual(result["next_after_id"], 11)
        continued = self.browser.global_search("VISIBLE_RESULT", after_id=11, limit=1)
        self.assertEqual([record["id"] for record in continued["records"]], [12])
        self.assertEqual(continued["next_after_id"], 12)
        finished = self.browser.global_search("VISIBLE_RESULT", after_id=12)
        self.assertEqual(finished["records"], [])
        self.assertEqual(finished["skipped_rows"], 1)
        self.assertFalse(finished["has_more"])

    def test_hidden_only_window_has_a_forward_cursor_and_no_false_empty_completion(self):
        self.add_auxiliary_rows()
        with patch.object(browse, "GLOBAL_SEARCH_MAX_ROWS", 2):
            result = self.browser.global_search("VISIBLE_RESULT", after_id=6)
        self.assertEqual(result["records"], [])
        self.assertEqual(result["skipped_rows"], 2)
        self.assertEqual(result["next_after_id"], 8)
        self.assertTrue(result["has_more"])

    def test_global_cache_avoids_rescanning_or_sorting_lotes_on_the_second_window(self):
        statements = []
        original = sqlite3.connect

        def connect(*args, **options):
            connection = original(*args, **options)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(browse.sqlite3, "connect", side_effect=connect):
            self.browser.global_search('"', limit=1)
            first = list(statements)
            statements.clear()
            self.browser.global_search('"', after_id=1, limit=1)
        self.assertTrue(any("FROM lotes" in sql for sql in first))
        self.assertFalse(any("FROM lotes" in sql for sql in statements))
        self.assertFalse(any("SELECT id,linhas FROM fontes" in sql for sql in statements))
        self.assertIsInstance(self.browser._global_plan, tuple)
        self.assertIsInstance(self.browser._global_plan[0], tuple)
        for sql in first + statements:
            if "FROM registros" in sql:
                self.assertNotIn("COUNT(", sql.upper())
                self.assertNotIn("OFFSET", sql.upper())
                self.assertIn("id>=", sql)
                self.assertIn("id<=", sql)
                plan = " ".join(str(row[-1]) for row in self.query("EXPLAIN QUERY PLAN " + sql))
                self.assertIn("SEARCH registros USING INTEGER PRIMARY KEY", plan)

    def test_concurrent_first_windows_publish_one_complete_immutable_plan(self):
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(lambda _: self.browser.global_search("FICTITIOUS"), range(4)))
        self.assertTrue(all([record["id"] for record in result["records"]] == [1, 2, 3] for result in results))
        self.assertEqual(self.browser._global_plan[2:], (6, 6))

    def test_cache_cap_fallback_stays_functional_and_detects_metadata_gaps(self):
        with patch.object(browse, "MAX_CACHED_LOTS", 1):
            first = self.browser.global_search('"', limit=1)
        self.assertTrue(self.browser._global_cache_disabled)
        self.assertEqual([record["id"] for record in first["records"]], [1])
        self.assertEqual([record["id"] for record in self.browser.global_search('"', after_id=1, limit=1)["records"]], [2])
        self.assertIsNone(self.browser._global_plan)

    def test_file_change_refuses_cached_metadata_instead_of_mixing_two_bases(self):
        self.browser.global_search("FICTITIOUS", limit=1)
        self.query("UPDATE configuracao SET valor='100' WHERE chave='geracao'")
        details = self.database.stat()
        os.utime(self.database, ns=(details.st_atime_ns, details.st_mtime_ns + 1000000000))
        with self.assertRaises(browse.AcervoBrowserUnavailable) as caught:
            self.browser.global_search("FICTITIOUS", after_id=1)
        self.assertEqual(caught.exception.reason, "database_changed")

    def test_real_corruption_skips_only_known_lot_remainders_and_preserves_original_bytes(self):
        page = self.query("SELECT rootpage FROM sqlite_schema WHERE name='registros'")[0][0]
        size = self.query("PRAGMA page_size")[0][0]
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
        before = self.fingerprint()
        cursor, skipped = 0, []
        while True:
            result = self.browser.global_search("ANYTHING", after_id=cursor)
            self.assertEqual(result["records"], [])
            self.assertEqual(result["scanned_rows"], 0)
            self.assertIsNone(result["last_examined"])
            skipped.extend(result["skipped_ranges"])
            if not result["has_more"]:
                break
            self.assertGreater(result["next_after_id"], cursor)
            cursor = result["next_after_id"]
        self.assertEqual([(item["from_id"], item["to_id"]) for item in skipped], [(1, 2), (3, 4), (5, 5), (6, 6)])
        self.assertTrue(all(item["reason"] == "unreadable" for item in skipped))
        self.assertEqual(result["cursor_position"], 6)
        self.assertEqual(self.fingerprint(), before)
        self.assertEqual(len(self.browser.sources()["sources"]), 3)
        with self.assertRaises(browse.AcervoBrowserUnavailable):
            self.browser.records(1)

    def test_good_prefix_survives_extended_corrupt_error_and_next_request_uses_fresh_snapshot(self):
        before = self.fingerprint()
        with self.record_fault(sqlite3.SQLITE_CORRUPT | (4 << 8), after_rows=1):
            result = self.browser.global_search("FICTITIOUS")
        self.assertEqual([record["id"] for record in result["records"]], [1])
        self.assertEqual(result["skipped_ranges"], [{"from_id": 2, "to_id": 2, "reason": "unreadable"}])
        self.assertEqual(result["last_examined"], 1)
        self.assertEqual(result["cursor_position"], 2)
        self.assertEqual(result["next_after_id"], 2)
        continued = self.browser.global_search("FICTITIOUS", after_id=2)
        self.assertEqual([record["id"] for record in continued["records"]], [3])
        self.assertEqual(self.fingerprint(), before)
        self.assertNotIn("PRIVATE SQLITE", json.dumps(result))

    def test_noncorrupt_sqlite_errors_and_cleanup_errors_never_become_skipped_ranges(self):
        for code in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_INTERRUPT):
            with self.subTest(code=code), self.record_fault(code):
                with self.assertRaises(browse.AcervoBrowserUnavailable):
                    self.browser.global_search("FICTITIOUS")
        for close_code in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_INTERRUPT):
            with self.subTest(close_code=close_code), self.record_fault(sqlite3.SQLITE_CORRUPT, close_code=close_code):
                with self.assertRaises(browse.AcervoBrowserUnavailable):
                    self.browser.global_search("FICTITIOUS")

    def test_missing_records_wrong_owner_or_invalid_ledger_are_not_silently_skipped(self):
        self.query("DELETE FROM registros WHERE id=2")
        with self.assertRaises(browse.AcervoBrowserUnavailable):
            self.browser.global_search("ABSENT")
        self.assertEqual(self.browser._global_plan[2:], (6, 6))

    def test_wrong_owner_with_coherent_counters_and_global_ledger_gaps_fail_controlled(self):
        original = self.database.read_bytes()
        cases = [
            ["UPDATE lotes SET fonte_id=2 WHERE primeiro_id=1",
             "UPDATE fontes SET linhas=1 WHERE id=1", "UPDATE fontes SET linhas=4 WHERE id=2"],
            ["DELETE FROM lotes WHERE primeiro_id=3"],
        ]
        for statements in cases:
            with self.subTest(statements=statements):
                self.database.write_bytes(original)
                self.browser = browse.AcervoBrowser(self.database)
                for sql in statements:
                    self.query(sql)
                with self.assertRaises(browse.AcervoBrowserUnavailable):
                    self.browser.global_search("ABSENT")

    def test_fallback_empty_or_truncated_remaining_ledger_never_claims_completion(self):
        class Rows:
            def __init__(self, values):
                self.values = values

            def fetchone(self):
                return self.values[0]

            def fetchall(self):
                return self.values

        class MetadataConnection:
            def __init__(self, lots):
                self.lots = lots

            def execute(self, sql, parameters=()):
                return Rows(self.lots if "WHERE ultimo_id" in sql else [(6,)])

        for lots in ([], [(1, 1, 2, 2)]):
            with self.subTest(lots=lots), patch.object(self.browser, "_plan", return_value=None):
                with self.assertRaises(browse.AcervoBrowserUnavailable):
                    self.browser._global_lots(MetadataConnection(lots), 0)

    def test_global_search_full_text_and_utf8_budget_are_not_limited_to_preview(self):
        data = json.dumps({"label": "é" * 10000 + "UNIQUE_FAR_TOKEN"}, ensure_ascii=False)
        self.query("UPDATE registros SET dados=? WHERE id=1", (data,))
        with patch.object(browse, "SEARCH_MAX_INPUT_BYTES", len(data.encode("utf-8"))):
            result = self.browser.global_search("UNIQUE_FAR_TOKEN")
        self.assertEqual([record["id"] for record in result["records"]], [1])
        self.assertNotIn("UNIQUE_FAR_TOKEN", result["records"][0]["data_preview"])
        self.assertTrue(result["records"][0]["text_truncated"])
        self.assertEqual(result["scanned_rows"], 1)
        self.assertEqual(result["next_after_id"], 1)
        self.assertTrue(result["scan_limited"])

    def test_empty_global_query_and_invalid_limits_are_rejected(self):
        for q in (None, True, "", " \t ", "\0", "X" * 257):
            with self.subTest(q=q), self.assertRaises(ValueError):
                self.browser.global_search(q)
        for options in ({"after_id": -1}, {"after_id": 2**53}, {"limit": True}, {"limit": 51}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.browser.global_search("anything", **options)


if __name__ == "__main__":
    unittest.main()
