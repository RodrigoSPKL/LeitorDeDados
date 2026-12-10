"""Browse committed fictitious ranges without scanning or repairing records."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import acervo_browser as browse
from leitor_dados.acervo_import import _open_database


class AcervoBrowserTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.database = self.root / "fictitious.sqlite"
        with closing(_open_database(self.database, self.root, cache_mib=16, encoding="auto")) as connection:
            connection.executemany("INSERT INTO fontes(id,caminho,assinatura,formato,estado,linhas,erro) VALUES(?,?,?,?,?,?,?)", [
                (1, "table-A.csv", "[]", "csv", "carregado", 3, None),
                (2, "notes_%_fictitious.txt", "[]", "text", "importando", 2, "PRIVATE ERROR MUST NOT PRINT"),
                (3, "attachment.bin", "[]", "binary", "carregado", 1, None),
            ])
            self.long_text = json.dumps({"texto": "\u00e9" * 10000}, ensure_ascii=False)
            connection.executemany("INSERT INTO registros VALUES(?,?,?,?,?,?,?)", [
                (1, 1, 1, "Example", "registro", '{"name":"FICTITIOUS <script>"}', None),
                (2, 1, 2, "Example", "registro", '{"name":"FICTITIOUS <script>"}', None),
                (3, 2, 1, "", "texto", '{"texto":"FICTITIOUS"}', None),
                (4, 2, 2, "", "texto", self.long_text, None),
                (5, 1, 3, "Example", "registro", '{"code":"00001"}', None),
                (6, 3, 1, "", "arquivo_bloco", '{"offset":0}', b"Z" * 100000),
            ])
            connection.executemany("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(?,?,?,?,?)", [
                (1, 1, 2, 2, "{}"), (2, 3, 4, 2, "{}"), (1, 5, 5, 1, "{}"), (3, 6, 6, 1, "{}"),
            ])
        self.browser = browse.AcervoBrowser(self.database)

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.database)) as connection:
            result = connection.execute(sql, parameters).fetchall()
            connection.commit()
            return result

    def fingerprint(self):
        return hashlib.sha256(self.database.read_bytes()).digest()

    def test_status_and_sources_use_controls_and_preserve_database(self):
        before = self.fingerprint()
        status = self.browser.status()
        self.assertEqual(status, {"state": "available", "total_records": 6, "total_sources": 3,
                                  "verification": "unconfirmed"})
        page = self.browser.sources(limit=1)
        self.assertEqual(page["sources"][0]["path"], "table-A.csv")
        self.assertTrue(page["has_more"])
        self.assertEqual(page["next_after_id"], 1)
        self.assertEqual([entry["id"] for entry in self.browser.sources(after_id=1)["sources"]], [2, 3])
        self.assertTrue(self.browser.sources(q="2")["sources"][0]["has_error"])
        self.assertNotIn("PRIVATE ERROR", json.dumps(page))
        self.assertEqual(self.fingerprint(), before)
        self.assertFalse(any(Path(str(self.database) + suffix).exists() for suffix in ("-journal", "-wal", "-shm")))

    def test_sources_search_treats_wildcards_and_sql_as_literal_text(self):
        for q in ("%", "_", "notes_%_"):
            self.assertEqual([row["id"] for row in self.browser.sources(q=q)["sources"]], [2])
        self.assertEqual(self.browser.sources(q="' OR 1=1 --")["sources"], [])
        self.assertEqual(self.browser.sources(q="table-A")["sources"][0]["id"], 1)

    def test_records_paginate_across_interleaved_ranges_preserving_duplicates(self):
        before = self.fingerprint()
        first = self.browser.records(1, limit=2)
        self.assertEqual([row["id"] for row in first["records"]], [1, 2])
        self.assertEqual(first["records"][0]["data_preview"], first["records"][1]["data_preview"])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_after_id"], 2)
        last = self.browser.records(1, after_id=first["next_after_id"], limit=2)
        self.assertEqual([row["id"] for row in last["records"]], [5])
        self.assertFalse(last["has_more"])
        self.assertIsNone(last["next_after_id"])
        self.assertEqual(self.browser.records(1, after_id=5)["records"], [])
        self.assertEqual(self.fingerprint(), before)

    def test_exact_page_boundary_does_not_invent_another_page(self):
        result = self.browser.records(2, limit=2)
        self.assertFalse(result["has_more"])
        self.assertEqual(len(result["records"]), 2)

    def test_previews_and_binary_metadata_are_bounded_without_binary_payload(self):
        result = self.browser.records(2)["records"][-1]
        self.assertTrue(result["text_truncated"])
        self.assertEqual(result["data_preview"], self.long_text[:8192])
        binary = self.browser.records(3)["records"][0]
        self.assertEqual(binary["binary_bytes"], 100000)
        self.assertFalse(binary["text_truncated"])
        self.assertNotIn("conteudo", binary)
        self.assertNotIn("ZZZZ", json.dumps(binary))

    def test_record_queries_use_primary_key_ranges_not_offsets_or_record_counts(self):
        statements = []
        original = sqlite3.connect

        def connect(*args, **options):
            connection = original(*args, **options)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(browse.sqlite3, "connect", side_effect=connect):
            self.browser.status()
            self.browser.records(1, after_id=1, limit=2)
        queries = [sql for sql in statements if "FROM registros" in sql]
        self.assertTrue(queries)
        self.assertIn("id>=2 AND id<=2", queries[0])
        self.assertFalse(any("OFFSET" in sql.upper() or "COUNT(" in sql.upper() for sql in queries))
        self.assertFalse(any("QUICK_CHECK" in sql.upper() or "INTEGRITY_CHECK" in sql.upper() for sql in statements))
        for sql in queries:
            self.assertIn("id>=", sql)
            self.assertIn("id<=", sql)
            self.assertIn("LIMIT", sql)
            plan = " ".join(str(row[-1]) for row in self.query("EXPLAIN QUERY PLAN " + sql))
            self.assertIn("SEARCH registros USING INTEGER PRIMARY KEY", plan)

    def test_real_corrupt_record_page_leaves_controls_browsable_and_raises_controlled_error(self):
        page = self.query("SELECT rootpage FROM sqlite_schema WHERE name='registros'")[0][0]
        page_size = self.query("PRAGMA page_size")[0][0]
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * page_size)
            stream.write(b"\xff")
        before = self.fingerprint()
        self.assertEqual(self.browser.status()["total_records"], 6)
        self.assertEqual(len(self.browser.sources()["sources"]), 3)
        with self.assertRaises(browse.AcervoBrowserUnavailable) as caught:
            self.browser.records(1)
        self.assertNotIn("malformed", str(caught.exception))
        self.assertEqual(self.fingerprint(), before)

    def test_mismatched_ledger_never_returns_another_sources_records(self):
        self.query("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(1,3,3,1,'{}')")
        with self.assertRaises(browse.AcervoBrowserUnavailable):
            self.browser.records(1)
        self.assertEqual([row["id"] for row in self.browser.records(2)["records"]], [3, 4])

    def test_missing_committed_row_is_an_error_and_other_source_stays_accessible(self):
        self.query("DELETE FROM registros WHERE id=2")
        with self.assertRaises(browse.AcervoBrowserUnavailable):
            self.browser.records(1)
        self.assertEqual([row["id"] for row in self.browser.records(2)["records"]], [3, 4])

    def test_scan_budget_advances_only_past_fully_examined_ranges(self):
        with patch.object(browse, "MAX_LOTS", 1):
            first = self.browser.records(1, limit=5)
        self.assertEqual([row["id"] for row in first["records"]], [1, 2])
        self.assertTrue(first["scan_limited"])
        self.assertEqual(first["next_after_id"], 2)
        last = self.browser.records(1, after_id=first["next_after_id"])
        self.assertEqual([row["id"] for row in last["records"]], [5])

    def test_missing_database_and_sidecars_are_never_created_recovered_or_changed(self):
        missing = self.root / "missing.sqlite"
        self.assertEqual(browse.AcervoBrowser(missing).status(), {"state": "missing"})
        self.assertFalse(missing.exists())
        before = self.fingerprint()
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.database) + suffix)
            sidecar.write_bytes(b"FICTITIOUS SIDECAR")
            with self.subTest(suffix=suffix), patch.object(browse.sqlite3, "connect") as connection:
                self.assertEqual(self.browser.status()["state"], "unavailable")
                with self.assertRaises(browse.AcervoBrowserUnavailable):
                    self.browser.sources()
                connection.assert_not_called()
            self.assertEqual(sidecar.read_bytes(), b"FICTITIOUS SIDECAR")
            sidecar.unlink()
        self.assertEqual(self.fingerprint(), before)

    def test_wal_header_and_foreign_marker_are_refused(self):
        before = self.database.read_bytes()
        for offset, replacement in ((18, b"\x02\x02"), (68, b"\x00\x00\x00\x00")):
            self.database.write_bytes(before[:offset] + replacement + before[offset + len(replacement):])
            self.assertEqual(self.browser.status()["state"], "unavailable")
            self.assertEqual(self.database.read_bytes(), before[:offset] + replacement + before[offset + len(replacement):])
        self.database.write_bytes(before)

    def test_changed_database_between_pages_requires_a_new_browser(self):
        self.browser.records(1, limit=1)
        self.query("UPDATE configuracao SET valor='99' WHERE chave='geracao'")
        details = self.database.stat()
        os.utime(self.database, ns=(details.st_atime_ns, details.st_mtime_ns + 1000000000))
        with self.assertRaises(browse.AcervoBrowserUnavailable) as caught:
            self.browser.records(1, after_id=1)
        self.assertEqual(caught.exception.reason, "database_changed")
        self.assertEqual(browse.AcervoBrowser(self.database).status()["state"], "available")

    def test_wrong_schema_and_unsafe_links_are_refused(self):
        linked = self.root / "hardlinked.sqlite"
        os.link(self.database, linked)
        self.assertEqual(browse.AcervoBrowser(linked).status()["state"], "unavailable")
        linked.unlink()
        self.query("CREATE VIEW unexpected AS SELECT * FROM registros")
        self.assertEqual(self.browser.status()["state"], "unavailable")

    def test_invalid_arguments_and_unknown_source_are_controlled(self):
        for options in ({"source_id": True}, {"source_id": "1 OR 1=1"}, {"source_id": 0},
                        {"source_id": 1, "limit": 51}, {"source_id": 1, "after_id": -1},
                        {"source_id": 1, "after_id": 2**53}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.browser.records(**options)
        for options in ({"q": "X" * 129}, {"q": "\0"}, {"limit": True}, {"limit": 101}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.browser.sources(**options)
        with self.assertRaises(browse.AcervoSourceNotFound):
            self.browser.records(99)

    def test_cooperative_query_budget_has_a_controlled_timeout(self):
        with patch.object(browse, "QUERY_SECONDS", -1):
            with self.assertRaises(browse.AcervoBrowserTimeout):
                self.browser.sources()

    @unittest.skipUnless(hasattr(sqlite3.Connection, "setlimit"), "SQLite per-connection limits unavailable")
    def test_oversized_record_is_controlled_without_losing_metadata_access(self):
        before = self.fingerprint()
        with patch.object(browse, "MAX_SQLITE_VALUE_BYTES", 1024):
            self.assertEqual(self.browser.status()["total_sources"], 3)
            self.assertEqual(len(self.browser.sources()["sources"]), 3)
            with self.assertRaises(browse.AcervoBrowserUnavailable):
                self.browser.records(2)
        self.assertEqual(self.fingerprint(), before)


if __name__ == "__main__":
    unittest.main()
