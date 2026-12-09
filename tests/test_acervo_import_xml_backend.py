"""A fixed protected XML backend survives rebuilds and durable resumes."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import acervo_import as acervo
from leitor_dados import acervo_isolation as isolation
from leitor_dados.acervo_types import SourceRecord


PROJECT = Path(__file__).resolve().parents[1]


class AcervoImportXmlBackendTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name).resolve()
        self.root = self.parent / "Fictitious archive"
        self.root.mkdir()
        self.output = self.parent / "Fictitious rebuild"
        self.output.mkdir()
        self.database = self.output / "rebuilt.sqlite"
        self.canonical = self.root / (self.root.name + ".sqlite")

    def workbook(self):
        from openpyxl import Workbook
        source = self.root / "fictitious.xlsx"
        workbook = Workbook()
        workbook.active.append(["code", "calculation"])
        for code in ("0001", "0001", "0002", "0003", "0004"):
            workbook.active.append([code, "=1+2"])
        workbook.save(source)
        workbook.close()
        return source

    def run_import(self, **options):
        defaults = {"database": self.database, "xml_backend": "python", "move_sources": False,
                    "batch_size": 2, "batch_mib": 4, "cache_mib": 16}
        return acervo.import_archive(self.root, **{**defaults, **options})

    def query(self, statement):
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(statement).fetchall()

    def assert_complete_rows(self):
        self.assertEqual(self.query("SELECT id FROM registros ORDER BY id"), [(i,) for i in range(1, 6)])
        values = [json.loads(row[0]) for row in self.query("SELECT dados FROM registros ORDER BY id")]
        self.assertEqual([row["code"] for row in values], ["0001", "0001", "0002", "0003", "0004"])
        self.assertEqual(values[0], values[1])
        self.assertEqual(values[0]["calculation"]["$excel_formula"], "=1+2")
        self.assertEqual(self.query("PRAGMA quick_check"), [("ok",)])

    def test_real_python_worker_import_preserves_old_bad_database_and_original_workbook(self):
        source = self.workbook()
        self.canonical.write_bytes(b"FICTITIOUS OLD INVALID DATABASE")
        sidecar = Path(str(self.canonical) + "-journal")
        sidecar.write_bytes(b"FICTITIOUS OLD JOURNAL")
        originals = {path: path.read_bytes() for path in (source, self.canonical, sidecar)}
        actual_reader = isolation.isolated_source
        options_seen, events = [], []

        def reader(path, **options):
            options_seen.append(options)
            yield from actual_reader(path, **options)

        with patch.object(isolation, "isolated_source", side_effect=reader):
            report = self.run_import(progress=events.append)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["files_moved"], 0)
        self.assertEqual(options_seen[0]["xml_backend"], "python")
        self.assertEqual(self.query("SELECT valor FROM configuracao WHERE chave='xml_backend'"), [("python",)])
        self.assertEqual(next(event for event in events if event["stage"] == "import_settings")["xml_backend"], "python")
        self.assert_complete_rows()
        for path, contents in originals.items():
            self.assertEqual(path.read_bytes(), contents)
        self.assertFalse((self.root / "SALVOS").exists())

    def test_python_backend_keeps_an_irregular_first_row_and_all_duplicate_occurrences(self):
        from openpyxl import Workbook
        source = self.root / "irregular.xlsx"
        workbook = Workbook()
        workbook.active.append([123, "FICTITIOUS FIRST ROW"])
        workbook.active.append([123, "FICTITIOUS FIRST ROW"])
        workbook.active.append([456, None, 789])
        workbook.save(source)
        workbook.close()
        original = source.read_bytes()
        report = self.run_import()
        self.assertEqual(report["status"], "complete", report)
        rows = self.query("SELECT id,tipo,dados FROM registros ORDER BY id")
        self.assertEqual([row[0] for row in rows], [1, 2, 3])
        self.assertEqual([row[1] for row in rows], ["registro"] * 3)
        values = [json.loads(row[2]) for row in rows]
        self.assertTrue(all(row["$xlsx_posicional"] is True for row in values))
        self.assertEqual([row["$linha_excel"] for row in values], [1, 2, 3])
        self.assertEqual([row["$valores"] for row in values],
                         [[123, "FICTITIOUS FIRST ROW"], [123, "FICTITIOUS FIRST ROW"], [456, None, 789]])
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(self.query("PRAGMA quick_check"), [("ok",)])

    def test_real_cli_python_external_rebuild_keeps_sources_and_persists_the_backend(self):
        source = self.workbook()
        self.canonical.write_bytes(b"FICTITIOUS OLD DATABASE FOR CLI")
        originals = {path: path.read_bytes() for path in (source, self.canonical)}
        command = [sys.executable, str(PROJECT / "scripts/importar_acervo.py"),
                   "--folder", str(self.root), "--database", str(self.database),
                   "--xml-backend", "python", "--manter-fontes",
                   "--batch-size", "2", "--batch-mib", "4", "--cache-mib", "16"]
        result = subprocess.run(command, cwd=self.parent, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(events[-1]["status"], "complete")
        self.assertEqual(events[-1]["files_moved"], 0)
        self.assertEqual(next(event for event in events if event["stage"] == "import_settings")["xml_backend"], "python")
        self.assertEqual(self.query("SELECT valor FROM configuracao WHERE chave='xml_backend'"), [("python",)])
        self.assert_complete_rows()
        for path, contents in originals.items():
            self.assertEqual(path.read_bytes(), contents)

    def test_real_process_exit_resumes_python_xml_batches_without_repeating_duplicates(self):
        source = self.workbook()
        original = source.read_bytes()
        program = """
import os,sys
from leitor_dados.acervo_import import import_archive
def event(value):
    if value.get('stage') == 'rows_committed':
        os._exit(77)
import_archive(sys.argv[1],database=sys.argv[2],xml_backend='python',
               move_sources=False,batch_size=2,batch_mib=4,cache_mib=16,progress=event)
"""
        result = subprocess.run([sys.executable, "-c", program, str(self.root), str(self.database)],
                                cwd=PROJECT, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 77, result.stderr)
        prefix = self.query("SELECT id,dados FROM registros ORDER BY id")
        self.assertEqual(len(prefix), 2)
        self.assertEqual(self.query("SELECT valor FROM configuracao WHERE chave='xml_backend'"), [("python",)])
        report = self.run_import()
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.query("SELECT id,dados FROM registros ORDER BY id")[:2], prefix)
        self.assert_complete_rows()
        self.assertEqual(source.read_bytes(), original)
        self.run_import()
        self.assert_complete_rows()

    def test_backend_mismatch_refuses_before_loading_or_moving_any_source(self):
        source = self.workbook()
        self.run_import()
        original_source, original_database = source.read_bytes(), self.database.read_bytes()
        with patch.object(acervo._Importer, "load") as load, patch.object(acervo._Importer, "move") as move:
            with self.assertRaises(acervo.AcervoImportError):
                self.run_import(xml_backend="default", move_sources=True)
            load.assert_not_called()
            move.assert_not_called()
        self.assertEqual(self.database.read_bytes(), original_database)
        self.assertEqual(source.read_bytes(), original_source)
        self.assertFalse((self.root / "SALVOS").exists())

    def test_legacy_missing_backend_means_default_without_a_metadata_migration(self):
        source = self.root / "notes.txt"
        source.write_bytes(b"FICTITIOUS OLD DEFAULT RECORD\n")
        self.run_import(xml_backend="default")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DELETE FROM configuracao WHERE chave='xml_backend'")
            connection.commit()
        before = self.query("SELECT id,dados FROM registros ORDER BY id")
        report = self.run_import(xml_backend="default")
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.query("SELECT id,dados FROM registros ORDER BY id"), before)
        self.assertEqual(self.query("SELECT valor FROM configuracao WHERE chave='xml_backend'"), [])
        original_database = self.database.read_bytes()
        with patch.object(acervo._Importer, "load") as load, patch.object(acervo._Importer, "move") as move:
            with self.assertRaises(acervo.AcervoImportError):
                self.run_import(xml_backend="python", move_sources=True)
            load.assert_not_called()
            move.assert_not_called()
        self.assertEqual(self.database.read_bytes(), original_database)
        self.assertEqual(source.read_bytes(), b"FICTITIOUS OLD DEFAULT RECORD\n")

    def test_even_an_existing_empty_database_cannot_change_backends(self):
        self.run_import(xml_backend="default")
        original_database = self.database.read_bytes()
        with self.assertRaises(acervo.AcervoImportError):
            self.run_import(xml_backend="python")
        self.assertEqual(self.database.read_bytes(), original_database)

    def test_invalid_backend_does_not_create_output_locks_or_touch_sources(self):
        source = self.workbook()
        original = source.read_bytes()
        for backend in ("unsafe", "PYTHON", "", None, True, []):
            with self.subTest(backend=backend), patch.object(acervo.sqlite3, "connect") as connect:
                with self.assertRaises(acervo.AcervoImportError):
                    self.run_import(xml_backend=backend)
                connect.assert_not_called()
                self.assertFalse(self.database.exists())
                self.assertFalse((self.root / acervo.LOCK_NAME).exists())
                self.assertFalse((self.output / acervo.LOCK_NAME).exists())
                self.assertEqual(source.read_bytes(), original)

    def test_python_xml_setting_does_not_change_the_xls_worker_call(self):
        source = self.root / "fictitious.xls"
        source.write_bytes(b"FICTITIOUS MOCK XLS SOURCE")

        def reader(path, **options):
            self.assertEqual(options["kind"], "xls")
            self.assertNotIn("xml_backend", options)
            yield SourceRecord("Example", "xls", {"code": "0001"}, None,
                               {"kind": "xls", "sheet": 0, "row": 2, "ordinal": 1})
            yield SourceRecord("", "controle", None, None,
                               {"kind": "xls", "sheet": 1, "row": 0, "ordinal": 1, "done": True})

        with patch.object(isolation, "isolated_source", side_effect=reader):
            report = self.run_import()
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.query("SELECT valor FROM configuracao WHERE chave='xml_backend'"), [("python",)])
        self.assertEqual(source.read_bytes(), b"FICTITIOUS MOCK XLS SOURCE")


if __name__ == "__main__":
    unittest.main()
