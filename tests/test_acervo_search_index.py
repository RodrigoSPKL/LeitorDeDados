"""Separate postings avoid full archive scans and verify every candidate."""
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from leitor_dados.acervo_browser import AcervoBrowser, AcervoBrowserUnavailable
from leitor_dados.acervo_import import _open_database
from leitor_dados import acervo_search_index as search


class AcervoSearchIndexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.source = self.root / "fictitious.sqlite"
        self.index = self.root / "fictitious-search.sqlite"
        self.rows = [
            {"texto": "FICTITIOUS 00000000100 source A"},
            {"texto": "FICTITIOUS source B x00000000100y"},
            {"texto": "aaa ___ aab ___ abb ___ bbb"},
            {"texto": "aaabbb and Straße"},
            {"texto": ""},
            {"texto": " Legal Entity Data - Basic "},
            {"texto": "— · —"},
            {"texto": " " * 10000 + "01 - Dados de Pessoa Física - Básico"},
            {"texto": "prefix " + "z" * 10000 + "FAR_AWAY_LITERAL"},
            {"texto": "x😀yz á\u0301bcd"},
        ]
        self.write_source(self.rows)
        self.build_index()
        self.browser = AcervoBrowser(self.source)
        self.reader = search.AcervoSearchIndex(self.source, self.index, browser=self.browser)

    def write_source(self, rows):
        with closing(_open_database(self.source, self.root, cache_mib=16, encoding="auto")) as connection:
            connection.execute("BEGIN")
            connection.executemany("INSERT INTO fontes(id,caminho,assinatura,formato,estado,linhas) VALUES(?,?,?,?,?,?)", [
                (1, "fiction-A.txt", "[]", "text", "carregado", (len(rows) + 1) // 2),
                (2, "fiction-B.txt", "[]", "text", "carregado", len(rows) // 2),
            ])
            connection.executemany("INSERT INTO registros VALUES(?,?,?,?,?,?,?)", [
                (i, 1 if i % 2 else 2, (i + 1) // 2, "", "texto", json.dumps(value, ensure_ascii=False), None)
                for i, value in enumerate(rows, 1)
            ])
            connection.executemany("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(?,?,?,?,?)", [
                (1 if i % 2 else 2, i, i, 1, "{}") for i in range(1, len(rows) + 1)
            ])
            connection.execute("COMMIT")

    def build_index(self, *, hidden=False, last_id=None, state="ready", overflow=()):
        limit = len(self.rows) if last_id is None else last_id
        identity = search._identity(self.source)
        with closing(sqlite3.connect(self.index)) as connection:
            metadata = dict(source_path=str(self.source), source_identity=json.dumps(identity), upper_id=len(self.rows),
                            last_id=limit, scanned_rows=limit, indexed_rows=limit,
                            hidden_rows=0, gap_rows=0, gap_count=0, state=state)
            search.create_index_schema(connection, metadata)
            for identifier, value in enumerate(self.rows[:limit], 1):
                raw = json.dumps(value, ensure_ascii=False)
                connection.execute("INSERT INTO fts_text(rowid,body) VALUES(?,?)", (identifier, raw.casefold()))
                numeric = search.numeric_terms(raw)
                if identifier in overflow or numeric is None:
                    connection.execute("INSERT INTO numeric_overflow VALUES(?)", (identifier,))
                elif numeric:
                    connection.execute("INSERT INTO fts_numeric(rowid,body) VALUES(?,?)", (identifier, numeric))
            connection.commit()

    def modify_index(self, sql, parameters=()):
        with closing(sqlite3.connect(self.index)) as connection:
            result = connection.execute(sql, parameters).fetchall()
            connection.commit()
            return result

    def test_numeric_lookup_preserves_leading_zeros_and_reads_only_matching_original_ids(self):
        statements = []
        original = sqlite3.connect

        def connect(*args, **options):
            connection = original(*args, **options)
            connection.set_trace_callback(statements.append)
            return connection

        before = hashlib.sha256(self.source.read_bytes()).digest()
        with patch.object(search.sqlite3, "connect", side_effect=connect):
            result = self.reader.search("00000000100")
        self.assertEqual([row["id"] for row in result["records"]], [1, 2])
        self.assertEqual([row["source"]["id"] for row in result["records"]], [1, 2])
        record_queries = [sql for sql in statements if "FROM registros" in sql]
        self.assertEqual(len(record_queries), 2)
        self.assertTrue(all("WHERE id=" in sql for sql in record_queries))
        self.assertFalse(any("LIKE" in sql or "COUNT(" in sql for sql in record_queries))
        self.assertTrue(any("FROM fts_numeric" in sql and "MATCH" in sql for sql in statements))
        self.assertEqual((result["mode"], result["candidate_rows"], result["scanned_rows"]), ("indexed", 2, 2))
        self.assertFalse(result["has_more"])
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), before)
        self.assertFalse(any(Path(str(self.source) + name).exists() for name in ("-wal", "-shm", "-journal")))

    def test_false_positive_trigram_intersection_is_verified_against_full_literal(self):
        result = self.reader.search("aaabbb")
        self.assertEqual([row["id"] for row in result["records"]], [4])
        self.assertEqual(result["candidate_rows"], 2)
        self.assertEqual(result["scanned_rows"], 2)

    def test_casefold_astral_combining_marks_json_punctuation_and_metacharacters_are_literal(self):
        for query, expected in (("SSE", [4]), ("x😀y", [10]), ("á\u0301b", [10]),
                                ('"texto"', [1, 2, 3, 4, 9, 10]), ("' OR 1=1 -- %_", [])):
            with self.subTest(query=ascii(query)):
                result = self.reader.search(query)
                self.assertEqual([row["id"] for row in result["records"]], expected)

    def test_hidden_full_text_is_removed_even_when_an_old_index_contains_its_postings(self):
        result = self.reader.search("Legal Entity Data - Basic")
        self.assertEqual(result["records"], [])
        self.assertEqual(result["skipped_rows"], 1)
        result = self.reader.search("Dados de Pessoa Física")
        self.assertEqual(result["records"], [])
        self.assertEqual(result["skipped_rows"], 1)

    def test_long_text_matches_outside_the_preview(self):
        result = self.reader.search("FAR_AWAY_LITERAL")
        self.assertEqual([row["id"] for row in result["records"]], [9])
        self.assertNotIn("FAR_AWAY_LITERAL", result["records"][0]["data_preview"])
        self.assertTrue(result["records"][0]["text_truncated"])

    def test_pagination_never_loses_a_candidate_and_keeps_only_confirmed_cursor_progress(self):
        identifiers, cursor = [], 0
        while True:
            result = self.reader.search('"texto"', after_id=cursor, limit=2)
            identifiers.extend(row["id"] for row in result["records"])
            if not result["has_more"]:
                break
            self.assertGreater(result["next_after_id"], cursor)
            self.assertEqual(result["next_after_id"], result["cursor_position"])
            cursor = result["next_after_id"]
        self.assertEqual(identifiers, [1, 2, 3, 4, 9, 10])

    def test_false_positive_only_window_continues_by_last_candidate_not_last_match(self):
        with patch.object(search, "MAX_CANDIDATES", 1):
            first = self.reader.search("aaabbb")
            second = self.reader.search("aaabbb", after_id=first["next_after_id"])
        self.assertEqual(first["records"], [])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_after_id"], 3)
        self.assertEqual([row["id"] for row in second["records"]], [4])
        self.assertFalse(second["has_more"])

    def test_missing_index_short_query_and_bad_bounds_do_not_fall_back_to_scanning(self):
        missing = search.AcervoSearchIndex(self.source, self.root / "missing.sqlite")
        self.assertEqual(missing.status(), {"state": "missing"})
        with patch.object(self.browser, "global_search", side_effect=AssertionError("No scan fallback")):
            with self.assertRaises(search.AcervoIndexUnavailable):
                missing.search("FICTITIOUS")
        for value in ("", "12", "a", "\x00abc", "x" * 257, None, True):
            with self.subTest(value=value), self.assertRaises(search.AcervoIndexQueryError):
                self.reader.search(value)
        for options in ({"limit": True}, {"limit": 51}, {"after_id": -1}, {"after_id": 2**53}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.reader.search("FICTITIOUS", **options)
        self.assertFalse((self.root / "missing.sqlite").exists())

    def test_partial_build_reports_coverage_without_claiming_complete_source_search(self):
        self.modify_index("UPDATE meta SET value='building' WHERE key='state'")
        for key in ("last_id", "scanned_rows", "indexed_rows"):
            self.modify_index("UPDATE meta SET value='2' WHERE key=?", (key,))
        result = self.reader.search("FICTITIOUS")
        self.assertEqual([row["id"] for row in result["records"]], [1, 2])
        self.assertEqual(result["index"]["state"], "building")
        self.assertEqual(result["index"]["last_id"], 2)
        self.assertEqual(result["index"]["upper_id"], 10)
        self.assertFalse(result["has_more"])

    def test_build_gap_warning_survives_even_zero_matches(self):
        for key, value in (("state", "partial"), ("scanned_rows", "9"), ("indexed_rows", "9"),
                           ("gap_rows", "1"), ("gap_count", "1")):
            self.modify_index("UPDATE meta SET value=? WHERE key=?", (value, key))
        result = self.reader.search("ABSENT_FICTITIOUS")
        self.assertEqual(result["records"], [])
        self.assertEqual(result["index"]["state"], "partial")
        self.assertEqual(result["index"]["gap_count"], 1)
        self.assertEqual(result["index"]["gap_rows"], 1)

    def test_stale_source_index_replacement_and_unicode_policy_mismatch_are_refused(self):
        self.assertEqual(self.reader.status()["state"], "ready")
        old = self.source.read_bytes()
        with self.source.open("ab") as stream:
            stream.write(b"X")
        self.assertEqual(self.reader.status()["state"], "stale")
        with self.assertRaises((search.AcervoIndexUnavailable, AcervoBrowserUnavailable)):
            self.reader.search("FICTITIOUS")
        self.source.write_bytes(old)
        self.reader = search.AcervoSearchIndex(self.source, self.index)
        self.modify_index("UPDATE meta SET value='FICTITIOUS_OLD_UNICODE' WHERE key='unicode_version'")
        self.assertEqual(self.reader.status()["state"], "unavailable")
        with self.assertRaises(search.AcervoIndexUnavailable):
            self.reader.search("FICTITIOUS")

    def test_numeric_overflow_candidates_are_merged_and_exactly_verified(self):
        self.modify_index("INSERT INTO numeric_overflow VALUES(3)")
        self.modify_index("INSERT INTO numeric_overflow VALUES(2)")
        result = self.reader.search("00000000100")
        self.assertEqual([row["id"] for row in result["records"]], [1, 2])
        self.assertEqual(result["candidate_rows"], 3)
        self.assertFalse(result["has_more"])

    def test_schema_and_counter_corruption_are_not_reported_as_empty_results(self):
        for value in ("-1", "true", str(2**53), "999"):
            original = self.modify_index("SELECT value FROM meta WHERE key='last_id'")[0][0]
            self.modify_index("UPDATE meta SET value=? WHERE key='last_id'", (value,))
            with self.subTest(value=value), self.assertRaises(search.AcervoIndexUnavailable):
                self.reader.search("FICTITIOUS")
            self.modify_index("UPDATE meta SET value=? WHERE key='last_id'", (original,))
        self.modify_index("CREATE VIEW unexpected_view AS SELECT 1")
        with self.assertRaises(search.AcervoIndexUnavailable):
            self.reader.search("FICTITIOUS")

    def test_wrong_record_owner_or_missing_record_is_controlled_not_silently_skipped(self):
        original = self.source.read_bytes()
        original_identity = search._identity(self.source)
        for sql in ("UPDATE registros SET fonte_id=2 WHERE id=1", "DELETE FROM registros WHERE id=1"):
            self.source.write_bytes(original)
            with closing(sqlite3.connect(self.source)) as connection:
                connection.execute(sql)
                connection.commit()
            self.modify_index("UPDATE meta SET value=? WHERE key='source_identity'", (json.dumps(search._identity(self.source)),))
            reader = search.AcervoSearchIndex(self.source, self.index)
            with self.subTest(sql=sql), self.assertRaises(search.AcervoIndexUnavailable):
                reader.search("FICTITIOUS")

    def test_numeric_term_generation_is_bounded_and_keeps_fixed_width_zero_tokens(self):
        self.assertEqual(search.numeric_terms("x00000000100y"), "n000000001 n000000010 n000000100")
        self.assertEqual(search.numeric_terms("123 12345678"), "")
        self.assertEqual(search.numeric_terms(None), "")
        with patch.object(search, "MAX_NUMERIC_TERMS", 1):
            self.assertIsNone(search.numeric_terms("00000000100"))
        with patch.object(search, "MAX_NUMERIC_WINDOWS", 2):
            self.assertIsNone(search.numeric_terms("000000000000"))

    def test_posting_queries_use_fts_rowid_seek_without_temporary_sort(self):
        with closing(sqlite3.connect(self.index)) as connection:
            for table, expression in (("fts_text", '"fic" AND "ict"'), ("fts_numeric", '"n000000001"')):
                plan = connection.execute(f"EXPLAIN QUERY PLAN SELECT rowid FROM {table} WHERE {table} MATCH ? AND rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",
                                          (expression, 0, 10, 501)).fetchall()
                details = " ".join(row[3] for row in plan)
                self.assertIn("VIRTUAL TABLE INDEX", details)
                self.assertNotIn("TEMP B-TREE", details)

    def test_maximum_query_and_casefold_expansion_use_bounded_candidate_clauses(self):
        queries = ["".join(chr(0x400 + i) for i in range(256)), "\u0390" * 256,
                   "".join(str((i * 7 + i // 7) % 10) for i in range(256))]
        for raw in queries:
            with self.subTest(query_ascii=ascii(raw[:4])):
                q, needle, table, expression = search._query(raw)
                self.assertEqual(q, raw)
                self.assertEqual(needle, raw.casefold())
                self.assertLessEqual(expression.count(" AND ") + 1, search.MAX_QUERY_TERMS)
                with closing(sqlite3.connect(self.index)) as connection:
                    connection.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH ? LIMIT 1", (expression,)).fetchall()
                self.assertEqual(self.reader.search(raw)["records"], [])

    def test_digit_heavy_fifty_thousand_rows_use_numeric_postings_and_matching_pk_reads_only(self):
        self.source.unlink()
        self.index.unlink()
        self.rows = [
            {"texto": "FICTITIOUS " + f"{(i * 524287 + 17000000000) % 10**11:011d}" +
             " PHONE " + f"{(i * 2147483647 + 31000000000) % 10**11:011d}" +
             " CODE " + f"{(i * 8191 + 123456789) % 10**14:014d}"}
            for i in range(1, 50001)
        ]
        self.write_source(self.rows)
        self.build_index()
        reader = search.AcervoSearchIndex(self.source, self.index)
        query = f"{(25001 * 524287 + 17000000000) % 10**11:011d}"
        expected = [i for i, value in enumerate(self.rows, 1) if query in json.dumps(value)]
        statements, original = [], sqlite3.connect

        def connect(*args, **options):
            connection = original(*args, **options)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(search.sqlite3, "connect", side_effect=connect):
            result = reader.search(query)
        self.assertEqual([row["id"] for row in result["records"]], expected)
        source_reads = [sql for sql in statements if "FROM registros" in sql]
        self.assertEqual(len(source_reads), len(expected))
        self.assertLessEqual(result["candidate_rows"], 2)
        self.assertTrue(all("WHERE id=" in sql for sql in source_reads))
        self.assertTrue(any("FROM fts_numeric" in sql and "MATCH" in sql for sql in statements))

    def test_wal_builder_growth_and_checkpoint_share_one_read_snapshot(self):
        with closing(sqlite3.connect(self.index, isolation_level=None)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO fts_text(fts_text) VALUES('delete-all')")
            for identifier, value in enumerate(self.rows[:2], 1):
                writer.execute("INSERT INTO fts_text(rowid,body) VALUES(?,?)", (identifier, json.dumps(value).casefold()))
            writer.execute("UPDATE meta SET value='building' WHERE key='state'")
            writer.execute("UPDATE meta SET value='2' WHERE key IN ('last_id','scanned_rows','indexed_rows')")
            writer.execute("COMMIT")
            with self.reader._connection(time.monotonic() + 5) as (snapshot, metadata):
                self.assertEqual(metadata["last_id"], 2)
                writer.execute("BEGIN IMMEDIATE")
                for identifier, value in enumerate(self.rows[2:], 3):
                    writer.execute("INSERT INTO fts_text(rowid,body) VALUES(?,?)", (identifier, json.dumps(value).casefold()))
                writer.execute("UPDATE meta SET value='ready' WHERE key='state'")
                writer.execute("UPDATE meta SET value='10' WHERE key IN ('last_id','scanned_rows','indexed_rows')")
                writer.execute("COMMIT")
                # Even an intentionally wider bound sees only its original FTS snapshot.
                self.assertEqual(self.reader._candidates(snapshot, "fts_text", '"tex"', 0, 10), [1, 2])
            result = self.reader.search('"texto"')
            self.assertEqual(result["index"]["last_id"], 10)
            self.assertEqual([row["id"] for row in result["records"]], [1, 2, 3, 4, 9, 10])

    def test_replaced_index_inode_requires_a_new_reader(self):
        self.assertEqual(self.reader.status()["state"], "ready")
        replacement = self.root / "replacement.sqlite"
        replacement.write_bytes(self.index.read_bytes())
        replacement.replace(self.index)
        self.assertEqual(self.reader.status(), {"state": "unavailable"})
        with self.assertRaises(search.AcervoIndexUnavailable):
            self.reader.search("FICTITIOUS")
        self.assertEqual(search.AcervoSearchIndex(self.source, self.index).status()["state"], "ready")

    def test_corrupt_candidate_is_explicit_and_other_sqlite_errors_are_not_skipped(self):
        original = sqlite3.connect

        def controlled_error(code):
            error = sqlite3.DatabaseError("PRIVATE FICTITIOUS SQL CONTENT")
            error.sqlite_errorcode = code
            return error

        class FaultConnection(sqlite3.Connection):
            code = sqlite3.SQLITE_CORRUPT

            def execute(self, sql, parameters=()):
                if "FROM registros WHERE id=?" in sql and parameters[0] == 1:
                    raise controlled_error(self.code)
                return super().execute(sql, parameters)

        def connect(*args, **options):
            return original(*args, **options, factory=FaultConnection)

        with patch.object(search.sqlite3, "connect", side_effect=connect):
            result = self.reader.search("FICTITIOUS")
            self.assertEqual(result["skipped_ranges"], [{"from_id": 1, "to_id": 1, "reason": "unreadable"}])
            self.assertEqual(result["candidate_rows"], 1)
            self.assertEqual(result["next_after_id"], 1)
            self.assertEqual(result["records"], [])
            self.assertTrue(result["has_more"])
            for code in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_INTERRUPT):
                FaultConnection.code = code
                with self.subTest(code=code), self.assertRaises(AcervoBrowserUnavailable):
                    self.reader.search("FICTITIOUS")
        continued = self.reader.search("FICTITIOUS", after_id=1)
        self.assertEqual([row["id"] for row in continued["records"]], [2])
        self.assertNotIn("PRIVATE", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
