"""Hide proven one-block binary sources without scanning their record table."""
from contextlib import closing
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

from leitor_dados import acervo_browser as browse
from tests import test_acervo_browser as fixtures


class AcervoSourceVisibilityTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    def add_sources(self, specifications):
        identifiers = []
        with closing(sqlite3.connect(self.database)) as connection:
            source_id = connection.execute("SELECT max(id) FROM fontes").fetchone()[0]
            record_id = connection.execute("SELECT max(id) FROM registros").fetchone()[0]
            for specification in specifications:
                source_id += 1
                identifiers.append(source_id)
                count = specification.get("count", 1)
                connection.execute("INSERT INTO fontes(id,caminho,assinatura,formato,estado,linhas) VALUES(?,?,'[]',?,'carregado',?)",
                                   (source_id, specification["name"], specification.get("format", "binary"), count))
                first = record_id + 1
                for ordinal in range(1, count + 1):
                    record_id += 1
                    payload = specification.get("content", b"XYZ")
                    data = specification.get("data", json.dumps({"bloco": ordinal, "bytes": len(payload) if payload is not None else 0}))
                    connection.execute("INSERT INTO registros VALUES(?,?,?,'',?,?,?)",
                                       (record_id, source_id, specification.get("ordinal", ordinal),
                                        specification.get("kind", "arquivo_bloco"), data, payload))
                if count:
                    connection.execute("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(?,?,?,?,'{}')",
                                       (source_id, first, record_id, count))
            connection.commit()
        return identifiers

    def source_ids(self, **options):
        return [source["id"] for source in self.browser.sources(**options)["sources"]]

    def test_confirmed_sole_binary_source_is_hidden_and_source_controls_are_unchanged(self):
        [hidden] = self.add_sources([{"name": "hidden-single.bin"}])
        before = self.fingerprint()
        page = self.browser.sources()
        self.assertEqual([row["id"] for row in page["sources"]], [1, 2, 3])
        self.assertEqual(page["hidden_sources"], 1)
        self.assertFalse(page["has_more"])
        self.assertEqual(self.browser.status()["total_sources"], 4)
        self.assertEqual(self.browser.status()["total_records"], 7)
        self.assertEqual(self.query("SELECT linhas FROM fontes WHERE id=?", (hidden,)), [(1,)])
        self.assertEqual(self.fingerprint(), before)

    def test_one_row_csv_text_unknown_descriptor_and_multi_block_sources_stay_visible(self):
        specifications = [
            {"name": "single-csv.csv", "format": "csv"},
            {"name": "single-text.txt", "format": "text"},
            {"name": "multi-block.bin", "count": 2},
            {"name": "extra-data.bin", "data": '{"bloco":1,"bytes":3,"note":"FICTITIOUS"}'},
            {"name": "wrong-length.bin", "data": '{"bloco":1,"bytes":4}'},
            {"name": "wrong-kind.bin", "kind": "mdb_arquivo_bloco"},
            {"name": "wrong-ordinal.bin", "ordinal": 2},
            {"name": "null-payload.bin", "data": '{"bloco":1,"bytes":0}', "content": None},
            {"name": "text-storage.bin", "content": "XYZ"},
            {"name": "truncated-json.bin", "data": " " * 9000 + '{"bloco":1,"bytes":3}'},
        ]
        identifiers = self.add_sources(specifications)
        self.assertEqual(self.source_ids(), [1, 2, 3, *identifiers])

    def test_empty_blob_is_hidden_but_a_missing_blob_is_preserved(self):
        empty, missing = self.add_sources([
            {"name": "empty.bin", "content": b""},
            {"name": "missing.bin", "content": None},
        ])
        self.assertNotIn(empty, self.source_ids())
        self.assertIn(missing, self.source_ids())

    def test_visible_lookahead_is_not_lost_when_hidden_sources_surround_it(self):
        _hidden_first, visible_first, _hidden_middle, visible_last = self.add_sources([
            {"name": "window-hidden-A.bin"},
            {"name": "window-visible-A.txt", "format": "text"},
            {"name": "window-hidden-B.bin"},
            {"name": "window-visible-B.txt", "format": "text"},
        ])
        first = self.browser.sources(q="window", limit=1)
        self.assertEqual([row["id"] for row in first["sources"]], [visible_first])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_after_id"], visible_first)
        self.assertFalse(first["scan_limited"])
        last = self.browser.sources(q="window", limit=1, after_id=first["next_after_id"])
        self.assertEqual([row["id"] for row in last["sources"]], [visible_last])
        self.assertFalse(last["has_more"])
        self.assertIsNone(last["next_after_id"])

    def test_all_hidden_metadata_window_has_a_forward_cursor_to_later_visible_source(self):
        identifiers = self.add_sources([{"name": f"budget-hidden-{i:03d}.bin"} for i in range(200)] +
                                       [{"name": "budget-visible.csv", "format": "csv"}])
        first = self.browser.sources(q="budget", limit=2)
        self.assertEqual(first["sources"], [])
        self.assertTrue(first["has_more"])
        self.assertTrue(first["scan_limited"])
        self.assertEqual(first["examined_sources"], 200)
        self.assertEqual(first["hidden_sources"], 200)
        self.assertEqual(first["next_after_id"], identifiers[-2])
        last = self.browser.sources(q="budget", limit=2, after_id=first["next_after_id"])
        self.assertEqual([row["id"] for row in last["sources"]], [identifiers[-1]])
        self.assertFalse(last["has_more"])

    def test_source_queries_use_record_primary_keys_and_reuse_the_pinned_cache(self):
        self.add_sources([{"name": "hidden.bin"}])
        statements = []
        original = sqlite3.connect
        def connect(*args, **options):
            connection = original(*args, **options)
            connection.set_trace_callback(statements.append)
            return connection
        with patch.object(browse.sqlite3, "connect", side_effect=connect):
            self.browser.sources()
            first = [sql for sql in statements if "FROM registros" in sql]
            statements.clear()
            self.browser.sources()
        self.assertTrue(first)
        self.assertFalse(any("FROM registros" in sql for sql in statements))
        for sql in first:
            self.assertIn("WHERE id=", sql)
            self.assertIn("LIMIT 1", sql)
            self.assertNotIn("COUNT(", sql.upper())
            self.assertNotIn("WHERE fonte_id", sql)
            self.assertIn("length(conteudo)", sql)
            self.assertIn("substr(dados", sql)
            plan = " ".join(str(row[-1]) for row in self.query("EXPLAIN QUERY PLAN " + sql))
            self.assertIn("SEARCH registros USING INTEGER PRIMARY KEY", plan)

    def test_literal_source_name_and_id_search_still_filter_hidden_sources(self):
        [hidden] = self.add_sources([{"name": "fictitious_%_hidden.bin"}])
        self.assertEqual(self.source_ids(q=str(hidden)), [])
        self.assertEqual(self.source_ids(q="%"), [2])
        self.assertEqual(self.source_ids(q="_"), [2])
        self.assertEqual(self.source_ids(q="' OR 1=1 --"), [])

    def test_corrupt_unknown_record_page_preserves_metadata_instead_of_hiding_sources(self):
        [hidden] = self.add_sources([{"name": "would-be-hidden.bin"}])
        rootpage = self.query("SELECT rootpage FROM sqlite_schema WHERE name='registros'")[0][0]
        page_size = self.query("PRAGMA page_size")[0][0]
        with self.database.open("r+b") as stream:
            stream.seek((rootpage - 1) * page_size)
            stream.write(b"\xff")
        before = self.fingerprint()
        self.assertEqual(self.source_ids(), [1, 2, 3, hidden])
        self.assertEqual(self.fingerprint(), before)

    def test_invalid_source_lot_metadata_fails_controlled_instead_of_hiding(self):
        [hidden] = self.add_sources([{"name": "hidden.bin"}])
        original = self.database.read_bytes()
        statements = ["DELETE FROM lotes WHERE fonte_id=?",
                      "UPDATE lotes SET linhas=2 WHERE fonte_id=?",
                      "UPDATE lotes SET ultimo_id=ultimo_id+1 WHERE fonte_id=?"]
        for sql in statements:
            with self.subTest(sql=sql):
                self.database.write_bytes(original)
                self.query(sql, (hidden,))
                browser = browse.AcervoBrowser(self.database)
                with self.assertRaises(browse.AcervoBrowserUnavailable) as caught:
                    browser.sources(q="hidden")
                self.assertEqual(caught.exception.reason, "invalid_ledger")

    def test_a_changed_file_cannot_reuse_the_old_hidden_source_cache(self):
        [hidden] = self.add_sources([{"name": "hidden.bin"}])
        self.assertEqual(self.source_ids(q="hidden"), [])
        self.query("UPDATE registros SET dados='FICTITIOUS CHANGED' WHERE fonte_id=?", (hidden,))
        info = self.database.stat()
        os.utime(self.database, ns=(info.st_atime_ns, info.st_mtime_ns + 1000000000))
        with self.assertRaises(browse.AcervoBrowserUnavailable) as caught:
            self.browser.sources(q="hidden")
        self.assertEqual(caught.exception.reason, "database_changed")
        fresh = browse.AcervoBrowser(self.database)
        self.assertEqual([row["id"] for row in fresh.sources(q="hidden")["sources"]], [hidden])


if __name__ == "__main__":
    unittest.main()
