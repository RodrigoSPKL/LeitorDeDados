"""Native reader failures do not abort unrelated sources or move partial XLSX."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados.acervo_import import import_archive
from leitor_dados.acervo_types import AcervoReadError, SourceRecord


class AcervoXlsxIsolationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Fictitious"
        self.root.mkdir()

    def run_import(self):
        return import_archive(self.root, batch_size=1, batch_mib=4, cache_mib=16)

    def rows(self):
        with closing(sqlite3.connect(self.root / "Fictitious.sqlite")) as connection:
            return connection.execute("SELECT id,fonte_id,ordem,tipo,dados FROM registros ORDER BY id").fetchall()

    def test_reader_crash_keeps_prefix_and_source_while_other_files_complete_then_resumes(self):
        workbook = self.root / "a.xlsx"
        workbook.write_bytes(b"fictional archive for mocked worker")
        (self.root / "z.txt").write_text("ANOTHER RECORD\n", encoding="utf-8")

        def crash(path, **options):
            yield SourceRecord("Example", "registro", {"code": "001"}, None,
                               {"kind": "xlsx", "ordinal": 1})
            failure = AcervoReadError("Fictitious native child failed; source preserved.")
            failure.details = {"worker": "xlsx", "child_exit_code": -11, "signal_name": "SIGSEGV"}
            raise failure

        with patch("leitor_dados.acervo_isolation.isolated_source", side_effect=crash):
            first = self.run_import()
        self.assertEqual(first["status"], "partial")
        self.assertEqual(first["failures"][0]["details"]["child_exit_code"], -11)
        self.assertTrue(workbook.exists())
        self.assertFalse((self.root / "SALVOS" / "a.xlsx").exists())
        self.assertTrue((self.root / "SALVOS" / "z.txt").is_file())
        self.assertEqual(len(self.rows()), 2)

        def resume(path, **options):
            self.assertEqual(options["checkpoint"]["ordinal"], 1)
            yield SourceRecord("Example", "registro", {"code": "002"}, None,
                               {"kind": "xlsx", "ordinal": 2})
            yield SourceRecord("", "controle", None, None,
                               {"kind": "xlsx", "ordinal": 2, "done": True})

        with patch("leitor_dados.acervo_isolation.isolated_source", side_effect=resume):
            second = self.run_import()
        self.assertEqual(second["status"], "complete")
        rows = self.rows()
        self.assertEqual([row[0] for row in rows], [1, 2, 3])
        self.assertEqual([json.loads(row[4])["code"] for row in rows if row[3] == "registro"], ["001", "002"])
        self.assertEqual((self.root / "SALVOS" / "a.xlsx").read_bytes(), b"fictional archive for mocked worker")

    def test_real_xlsx_worker_keeps_formulas_duplicates_and_saved_source(self):
        from openpyxl import Workbook
        workbook = self.root / "sample.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.append(["code", "calculation"])
        sheet.append(["0001", "=1+2"])
        sheet.append(["0001", "=1+2"])
        book.save(workbook)
        book.close()
        original = workbook.read_bytes()
        report = self.run_import()
        self.assertFalse(report["failures"], report)
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][4], rows[1][4])
        self.assertEqual(json.loads(rows[0][4])["calculation"]["$excel_formula"], "=1+2")
        self.assertEqual((self.root / "SALVOS" / "sample.xlsx").read_bytes(), original)
        again = self.run_import()
        self.assertEqual(again["rows"], 2)
        self.assertEqual(len(self.rows()), 2)


if __name__ == "__main__":
    unittest.main()
