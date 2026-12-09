"""Read-only full Excel preflight uses fictitious controls and workbooks."""
import base64
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

from leitor_dados import acervo_excel_check as check
from leitor_dados.acervo_import import APPLICATION_ID, LOCK_NAME, _signature
from leitor_dados.acervo_types import AcervoReadError, SourceRecord
from tests.test_acervo_legacy import _XLS


PROJECT = Path(__file__).resolve().parents[1]


class AcervoExcelCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Fictitious archive"
        self.root.mkdir()
        self.database = self.root / "Fictitious archive.sqlite"
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
            connection.execute("CREATE TABLE configuracao(chave TEXT PRIMARY KEY,valor TEXT)")
            connection.executemany("INSERT INTO configuracao VALUES (?,?)",
                                   [("raiz", str(self.root)), ("formato", "1"), ("encoding", "auto")])
            connection.execute("CREATE TABLE fontes(id INTEGER PRIMARY KEY,caminho TEXT,formato TEXT,"
                               "assinatura TEXT,estado TEXT,linhas INTEGER,checkpoint TEXT)")
            connection.execute("CREATE TABLE registros(id INTEGER PRIMARY KEY,dados TEXT)")
            connection.execute("INSERT INTO registros VALUES (1,'DO NOT READ THIS RECORD')")
            connection.commit()

    def add_source(self, source_id, name, payload, kind="xlsx", state="importando"):
        source = self.root / name
        source.write_bytes(payload)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("INSERT INTO fontes VALUES (?,?,?,?,?,?,?)",
                               (source_id, name, kind, json.dumps(_signature(source)), state, 123,
                                json.dumps({"kind": kind, "ordinal": 123})))
            connection.commit()
        return source

    def make_xlsx(self, name="fictitious.xlsx"):
        from openpyxl import Workbook
        source = self.root / name
        workbook = Workbook()
        workbook.active.append(["code", "private_cell"])
        workbook.active.append(["00001", "FICTITIOUS CELL MUST NOT PRINT"])
        workbook.active.append(["00001", "FICTITIOUS CELL MUST NOT PRINT"])
        workbook.save(source)
        workbook.close()
        return source.read_bytes()

    @staticmethod
    def item(kind="xlsx", ordinal=1, done=False):
        return SourceRecord("", "controle" if done else ("xls" if kind == "xls" else "registro"),
                            None if done else {"private": "FICTITIOUS SECRET CELL"}, None,
                            {"kind": kind, "ordinal": ordinal, "done": done})

    def test_real_entire_xls_and_xlsx_read_without_touching_corrupt_records_tree_or_originals(self):
        xls = self.add_source(1, "fictitious.xls", zlib.decompress(base64.b64decode(_XLS)), "xls")
        xlsx = self.add_source(2, "fictitious.xlsx", self.make_xlsx())
        self.add_source(3, "complete.xls", b"ALREADY LOADED MUST NOT BE READ", "xls", "carregado")
        self.add_source(4, "notes.txt", b"TEXT IS NOT EXCEL", "text")
        with closing(sqlite3.connect(self.database)) as connection:
            page = connection.execute("SELECT rootpage FROM sqlite_schema WHERE name='registros'").fetchone()[0]
            size = connection.execute("PRAGMA page_size").fetchone()[0]
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
        preserved = {path: path.read_bytes() for path in (self.database, xls, xlsx)}
        statements, events = [], []
        original_connect = sqlite3.connect

        def connect(*args, **options):
            connection = original_connect(*args, **options)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(check.sqlite3, "connect", side_effect=connect):
            report = check.check_pending_excel(self.database, progress=events.append)
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual([(source["source_id"], source["rows"]) for source in report["sources"]], [(1, 4), (2, 2)])
        for path, contents in preserved.items():
            self.assertEqual(path.read_bytes(), contents)
        self.assertFalse(any("from registros" in statement.lower() or "quick_check" in statement.lower()
                             for statement in statements), statements)
        output = json.dumps(events)
        for private in ("FICTITIOUS CELL MUST NOT PRINT", "DO NOT READ THIS RECORD", "fictitious.xlsx", "fictitious.xls"):
            self.assertNotIn(private, output)
        self.assertFalse((self.root / "SALVOS").exists())

    def test_worker_failure_keeps_bounded_technical_fields_and_continues_next_source_from_start(self):
        sources = [self.add_source(1, "first.xlsx", b"FIRST FICTITIOUS SOURCE"),
                   self.add_source(2, "second.xlsx", b"SECOND FICTITIOUS SOURCE")]
        originals = {path: path.read_bytes() for path in [self.database, *sources]}
        calls, events = [], []

        def worker(path, **options):
            calls.append(options)
            yield self.item()
            if path == sources[0]:
                error = AcervoReadError("DO NOT PRINT THIS PRIVATE ERROR MESSAGE")
                error.details = {"child_exit_code": -11, "signal": 11, "signal_name": "SIGSEGV",
                                 "protocol_error": "missing_completion", "diagnostic": "PRIVATE C STACK AND PATH"}
                raise error
            yield self.item(ordinal=2)
            yield self.item(ordinal=2, done=True)

        with patch.object(check, "isolated_source", side_effect=worker):
            report = check.check_pending_excel(self.database, progress=events.append)
        self.assertEqual((report["checked"], report["passed"], report["failed"]), (2, 1, 1))
        self.assertEqual(report["sources"][0]["child_exit_code"], -11)
        self.assertEqual(report["sources"][0]["signal_name"], "SIGSEGV")
        self.assertEqual([options["checkpoint"] for options in calls], [None, None])
        output = json.dumps([report, events])
        self.assertNotIn("PRIVATE", output)
        self.assertNotIn("first.xlsx", output)
        self.assertNotIn("FICTITIOUS SECRET CELL", output)
        for path, contents in originals.items():
            self.assertEqual(path.read_bytes(), contents)

    def test_journal_wal_and_shm_each_refuse_before_any_sql_connection(self):
        original = self.database.read_bytes()
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.database) + suffix)
            sidecar.write_bytes(b"FICTITIOUS SIDECAR MUST BE PRESERVED")
            with self.subTest(suffix=suffix), patch.object(check.sqlite3, "connect") as connect:
                with self.assertRaises(check.AcervoExcelCheckError) as caught:
                    check.check_pending_excel(self.database)
                connect.assert_not_called()
                self.assertEqual(caught.exception.reason, "sidecar_present")
            self.assertEqual(sidecar.read_bytes(), b"FICTITIOUS SIDECAR MUST BE PRESERVED")
            self.assertEqual(self.database.read_bytes(), original)
            sidecar.unlink()

    def test_wal_header_without_sidecars_still_refuses_before_sql(self):
        with self.database.open("r+b") as stream:
            stream.seek(18)
            stream.write(b"\x02\x02")
        original = self.database.read_bytes()
        with patch.object(check.sqlite3, "connect") as connect:
            with self.assertRaises(check.AcervoExcelCheckError) as caught:
                check.check_pending_excel(self.database)
            connect.assert_not_called()
            self.assertEqual(caught.exception.reason, "wal_or_unknown_mode")
        self.assertEqual(self.database.read_bytes(), original)

    def test_changed_signature_and_escape_path_are_rejected_without_reading_sources(self):
        changed = self.add_source(1, "changed.xlsx", b"BEFORE")
        outside = self.root.parent / "outside.xlsx"
        outside.write_bytes(b"OUTSIDE THE SOURCE ROOT")
        self.add_source(2, "placeholder.xlsx", b"PLACEHOLDER")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE fontes SET caminho=?,assinatura=? WHERE id=2",
                               ("../outside.xlsx", json.dumps(_signature(outside))))
            connection.commit()
        changed.write_bytes(b"AFTER SOURCE WAS CHANGED")
        original = self.database.read_bytes()
        with patch.object(check, "isolated_source") as worker:
            report = check.check_pending_excel(self.database)
            worker.assert_not_called()
        self.assertEqual(report["failed"], 2)
        self.assertEqual([item["reason"] for item in report["sources"]],
                         ["source_changed", "unsafe_source_path"])
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(outside.read_bytes(), b"OUTSIDE THE SOURCE ROOT")

    def test_missing_completion_is_failure_even_when_prefix_was_read(self):
        source = self.add_source(1, "incomplete.xlsx", b"FICTITIOUS SOURCE")

        def incomplete(*args, **options):
            yield self.item()

        with patch.object(check, "isolated_source", side_effect=incomplete):
            report = check.check_pending_excel(self.database)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["sources"][0]["rows"], 1)
        self.assertEqual(report["sources"][0]["reason"], "source_incomplete")
        self.assertEqual(source.read_bytes(), b"FICTITIOUS SOURCE")

    def test_unsafe_recorded_roots_are_rejected_before_creating_any_lock(self):
        repository = self.root.parent / "Fictitious repository"
        repository.mkdir()
        (repository / ".git").mkdir()
        backup = self.root.parent / "backup"
        backup.mkdir()
        saved = self.root.parent / "SALVOS"
        saved.mkdir()
        for root in (Path(self.root.anchor), Path.home().resolve(), repository, backup, saved):
            with closing(sqlite3.connect(self.database)) as connection:
                connection.execute("UPDATE configuracao SET valor=? WHERE chave='raiz'", (str(root),))
                connection.commit()
            original = self.database.read_bytes()
            with self.subTest(root=root), patch.object(check, "_lock") as lock:
                with self.assertRaises(check.AcervoExcelCheckError) as caught:
                    check.check_pending_excel(self.database)
                self.assertEqual(caught.exception.reason, "unsafe_source_root")
                lock.assert_not_called()
                self.assertEqual(self.database.read_bytes(), original)

    def test_original_root_lock_prevents_a_parallel_preflight(self):
        self.add_source(1, "locked.xlsx", b"FICTITIOUS SOURCE")
        with check._lock(self.root / LOCK_NAME), patch.object(check, "isolated_source") as worker:
            with self.assertRaises(ValueError):
                check.check_pending_excel(self.database)
            worker.assert_not_called()

    def test_real_cli_reports_only_counts_and_keeps_database_and_source_bytes(self):
        source = self.add_source(1, "cli.xlsx", self.make_xlsx("cli.xlsx"))
        originals = {path: path.read_bytes() for path in (self.database, source)}
        result = subprocess.run([sys.executable, str(PROJECT / "scripts/verificar_excel_acervo.py"),
                                 "--database", str(self.database)], cwd=self.root.parent,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual((report["status"], report["checked"], report["passed"]), ("passed", 1, 1))
        self.assertEqual(report["sources"][0]["rows"], 2)
        self.assertNotIn("cli.xlsx", result.stdout + result.stderr)
        self.assertNotIn("FICTITIOUS CELL MUST NOT PRINT", result.stdout + result.stderr)
        for path, contents in originals.items():
            self.assertEqual(path.read_bytes(), contents)


if __name__ == "__main__":
    unittest.main()
