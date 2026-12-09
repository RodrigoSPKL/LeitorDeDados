"""Availability checks read metadata only and keep fictitious originals intact."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import acervo_source_audit as audit
from leitor_dados.acervo_excel_check import AcervoExcelCheckError
from leitor_dados.acervo_import import APPLICATION_ID, _signature


PROJECT = Path(__file__).resolve().parents[1]


class AcervoSourceAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Fictitious originals"
        self.root.mkdir()
        self.database = self.root / "Fictitious originals.sqlite"
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
            connection.execute("CREATE TABLE configuracao(chave TEXT PRIMARY KEY,valor TEXT)")
            connection.executemany("INSERT INTO configuracao VALUES (?,?)",
                                   [("raiz", str(self.root)), ("formato", "1"), ("encoding", "auto")])
            connection.execute("CREATE TABLE fontes(id INTEGER PRIMARY KEY,caminho TEXT,destino TEXT,"
                               "estado TEXT,assinatura TEXT)")
            connection.execute("CREATE TABLE registros(id INTEGER PRIMARY KEY,dados TEXT)")
            connection.execute("INSERT INTO registros VALUES (1,'FICTITIOUS PRIVATE RECORD MUST NOT PRINT')")
            connection.commit()

    def add_source(self, source_id, name, data=b"SAME FICTITIOUS SOURCE CONTENT\n", state="carregado"):
        source = self.root / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(data)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("INSERT INTO fontes VALUES (?,?,NULL,?,?)",
                               (source_id, name, state, json.dumps(_signature(source))))
            connection.commit()
        return source

    @staticmethod
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_all_original_occurrences_present_even_equal_content_and_no_names_or_contents_emitted(self):
        first = self.add_source(1, "one/private-name.txt")
        second = self.add_source(2, "two/private-name.txt", state="importando")
        snapshots = {path: self.digest(path) for path in (self.database, first, second)}
        events = []
        report = audit.audit_sources(self.database, progress=events.append)
        self.assertTrue(report["ready_for_fresh_rebuild"], report)
        self.assertEqual(report["status"], "ready")
        self.assertEqual((report["expected_sources"], report["checked_sources"], report["files_present"]), (2, 2, 2))
        self.assertEqual((report["files_missing"], report["files_changed"], report["files_in_SALVOS"]), (0, 0, 0))
        self.assertEqual(report["states"], {"carregado": 1, "importando": 1, "movendo": 0, "movido": 0})
        self.assertEqual(report["issues"], [])
        for path, expected in snapshots.items():
            self.assertEqual(self.digest(path), expected)
        rendered = json.dumps([report, events])
        for secret in ("PRIVATE", "SOURCE CONTENT", "private-name.txt", str(self.root)):
            self.assertNotIn(secret, rendered)
        self.assertFalse((self.root / "SALVOS").exists())

    def test_missing_and_changed_originals_block_ready_without_changing_any_input(self):
        changed = self.add_source(1, "changed.txt")
        missing = self.add_source(2, "missing.txt")
        changed.write_bytes(b"DIFFERENT FICTITIOUS LENGTH AND CONTENT\n")
        missing.unlink()
        snapshots = {path: self.digest(path) for path in (self.database, changed)}
        report = audit.audit_sources(self.database)
        self.assertFalse(report["ready_for_fresh_rebuild"])
        self.assertEqual(report["status"], "not_ready")
        self.assertEqual((report["files_present"], report["files_missing"], report["files_changed"]), (1, 1, 1))
        self.assertEqual(report["issues"], [{"source_id": 1, "reason": "source_changed"},
                                             {"source_id": 2, "reason": "source_missing"}])
        for path, expected in snapshots.items():
            self.assertEqual(self.digest(path), expected)
        self.assertFalse(missing.exists())

    def test_moved_source_in_salvos_requires_reconcile_even_when_saved_file_matches(self):
        source = self.add_source(1, "original.txt", state="movido")
        salvos = self.root / "SALVOS"
        salvos.mkdir()
        saved = salvos / source.name
        source.rename(saved)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE fontes SET destino=? WHERE id=1", ("SALVOS/original.txt",))
            connection.commit()
        snapshots = {path: self.digest(path) for path in (self.database, saved)}
        report = audit.audit_sources(self.database)
        self.assertFalse(report["ready_for_fresh_rebuild"])
        self.assertEqual((report["files_in_SALVOS"], report["sources_requiring_reconcile"]), (1, 1))
        self.assertEqual({item["reason"] for item in report["issues"]},
                         {"saved_sources_require_reconcile", "source_missing"})
        for path, expected in snapshots.items():
            self.assertEqual(self.digest(path), expected)
        self.assertFalse(source.exists())

    def test_movendo_source_still_original_and_no_destination_blocks_blind_rebuild(self):
        source = self.add_source(1, "unmoved.txt", state="movendo")
        report = audit.audit_sources(self.database)
        self.assertFalse(report["ready_for_fresh_rebuild"])
        self.assertEqual(report["files_present"], 1)
        self.assertEqual({item["reason"] for item in report["issues"]},
                         {"saved_sources_require_reconcile", "missing_saved_destination"})
        self.assertTrue(source.exists())

    def test_corrupt_records_tree_is_not_read_and_sql_is_read_only_controls_only(self):
        source = self.add_source(1, "ordinary.txt")
        with closing(sqlite3.connect(self.database)) as connection:
            page = connection.execute("SELECT rootpage FROM sqlite_schema WHERE name='registros'").fetchone()[0]
            size = connection.execute("PRAGMA page_size").fetchone()[0]
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
        snapshots = {path: self.digest(path) for path in (self.database, source)}
        statements = []
        original_connect = sqlite3.connect

        def connect(*args, **options):
            self.assertIn("mode=ro", args[0])
            self.assertTrue(options["uri"])
            connection = original_connect(*args, **options)
            connection.set_trace_callback(statements.append)
            return connection

        original_open = Path.open

        def path_open(path, *args, **options):
            if path == source:
                raise AssertionError("Source contents must not be opened")
            return original_open(path, *args, **options)

        with patch.object(audit.sqlite3, "connect", side_effect=connect), patch.object(Path, "open", path_open):
            report = audit.audit_sources(self.database)
        self.assertTrue(report["ready_for_fresh_rebuild"], report)
        self.assertFalse(report["registros_scanned"])
        self.assertFalse(report["source_contents_read"])
        for statement in statements:
            self.assertNotIn("registros", statement.lower())
            if "quick_check" in statement.lower():
                self.assertIn(statement, ["PRAGMA main.quick_check('configuracao')",
                                          "PRAGMA main.quick_check('fontes')"])
            self.assertNotIn("insert", statement.lower())
            self.assertNotIn("update", statement.lower())
        for path, expected in snapshots.items():
            self.assertEqual(self.digest(path), expected)

    def test_sidecars_each_refuse_sql_and_preserve_files(self):
        original = self.digest(self.database)
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.database) + suffix)
            sidecar.write_bytes(b"FICTITIOUS SIDECAR")
            with self.subTest(suffix=suffix), patch.object(audit.sqlite3, "connect") as connect:
                with self.assertRaises(AcervoExcelCheckError) as caught:
                    audit.audit_sources(self.database)
                self.assertEqual(caught.exception.reason, "sidecar_present")
                connect.assert_not_called()
            self.assertEqual(sidecar.read_bytes(), b"FICTITIOUS SIDECAR")
            self.assertEqual(self.digest(self.database), original)
            sidecar.unlink()

    def test_unsafe_original_path_and_saved_destination_are_bounded_issue_codes(self):
        source = self.add_source(1, "placeholder.txt")
        outside = self.root.parent / "private-outside.txt"
        outside.write_bytes(b"UNRELATED OUTSIDE CONTENT")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE fontes SET caminho=?,destino=? WHERE id=1",
                               ("../private-outside.txt", "../private-outside.txt"))
            connection.commit()
        snapshots = {path: self.digest(path) for path in (self.database, source, outside)}
        report = audit.audit_sources(self.database)
        self.assertFalse(report["ready_for_fresh_rebuild"])
        self.assertEqual({issue["reason"] for issue in report["issues"]}, {"unsafe_source_path"})
        self.assertNotIn("private-outside", json.dumps(report))
        for path, expected in snapshots.items():
            self.assertEqual(self.digest(path), expected)

    def test_invalid_signatures_reserved_original_and_duplicate_path_are_not_ready(self):
        source = self.add_source(1, "kept.txt")
        self.add_source(2, "invalid.txt")
        self.add_source(3, "SALVOS/excluded.txt")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE fontes SET assinatura='[true,1,2,3]' WHERE id=2")
            connection.execute("INSERT INTO fontes SELECT 4,caminho,NULL,estado,assinatura FROM fontes WHERE id=1")
            connection.commit()
        report = audit.audit_sources(self.database)
        self.assertFalse(report["ready_for_fresh_rebuild"])
        self.assertEqual({issue["reason"] for issue in report["issues"]},
                         {"invalid_source_signature", "source_excluded_from_fresh_inventory"})
        self.assertEqual(report["checked_sources"], 4)
        self.assertTrue(source.exists())

    def test_foreign_header_wal_header_and_nonphysical_controls_fail_closed(self):
        for operation, reason in (("PRAGMA application_id=0", "foreign_database"),
                                  ("DROP TABLE fontes", "invalid_control_tables")):
            with self.subTest(reason=reason):
                other = self.root / (reason + ".sqlite")
                other.write_bytes(self.database.read_bytes())
                with closing(sqlite3.connect(other)) as connection:
                    connection.execute(operation)
                    connection.commit()
                before = self.digest(other)
                with self.assertRaises(AcervoExcelCheckError) as caught:
                    audit.audit_sources(other)
                self.assertEqual(caught.exception.reason, reason)
                self.assertEqual(self.digest(other), before)
        with self.database.open("r+b") as stream:
            stream.seek(18)
            stream.write(b"\x02\x02")
        with patch.object(audit.sqlite3, "connect") as connect:
            with self.assertRaises(AcervoExcelCheckError) as caught:
                audit.audit_sources(self.database)
            self.assertEqual(caught.exception.reason, "wal_or_unknown_mode")
            connect.assert_not_called()

    def test_cli_emits_compact_ready_result_and_bounded_failure_without_private_paths(self):
        self.add_source(1, "private-name.txt")
        command = [sys.executable, str(PROJECT / "scripts" / "conferir_fontes_acervo.py"),
                   "--database", str(self.database)]
        result = subprocess.run(command, cwd=PROJECT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        self.assertTrue(report["ready_for_fresh_rebuild"])
        self.assertEqual(report["stage"], "source_audit_complete")
        self.assertNotIn("private-name", result.stdout + result.stderr)
        sidecar = Path(str(self.database) + "-journal")
        sidecar.write_bytes(b"PRESERVE ME")
        failed = subprocess.run(command, cwd=PROJECT, capture_output=True, text=True, timeout=30)
        self.assertEqual(failed.returncode, 1)
        error = json.loads(failed.stderr.splitlines()[-1])
        self.assertEqual(error["reason"], "sidecar_present")
        self.assertNotIn(str(self.root), failed.stdout + failed.stderr)
        self.assertEqual(sidecar.read_bytes(), b"PRESERVE ME")


if __name__ == "__main__":
    unittest.main()
