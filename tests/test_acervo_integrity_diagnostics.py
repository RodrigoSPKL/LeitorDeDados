"""Read-only structural diagnostics and movement gates with fictitious data."""
from contextlib import closing
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import acervo_import as acervo


class AcervoIntegrityDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Fictitious"
        self.root.mkdir()
        self.source = self.root / "records.txt"
        self.original = b"FICTIONAL PRIVATE PAYLOAD\nFICTIONAL PRIVATE PAYLOAD\n"
        self.source.write_bytes(self.original)
        self.database = self.root / "Fictitious.sqlite"
        self.run_import(move_sources=False)

    def run_import(self, **options):
        return acervo.import_archive(self.root, batch_size=1, batch_mib=4, cache_mib=16, **options)

    @staticmethod
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def corrupt_records_page(self):
        with closing(sqlite3.connect(self.database)) as connection:
            page = connection.execute("SELECT rootpage FROM sqlite_schema WHERE name='registros'").fetchone()[0]
            size = connection.execute("PRAGMA page_size").fetchone()[0]
            connection.execute("UPDATE configuracao SET valor='-1' WHERE chave='verificada'")
            connection.commit()
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            self.assertEqual(stream.read(1), b"\x0d")
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
            stream.flush()
            os.fsync(stream.fileno())

    def test_metadata_diagnostics_are_bounded_and_do_not_scan_records_or_change_database(self):
        from leitor_dados import acervo_diagnostics as diagnostics
        before = self.digest(self.database)
        statements = []
        native_connect = sqlite3.connect

        class TracedConnection(sqlite3.Connection):
            def execute(self, statement, *args, **options):
                statements.append(statement)
                return super().execute(statement, *args, **options)

        def connect(*args, **options):
            options["factory"] = TracedConnection
            return native_connect(*args, **options)

        with patch.object(diagnostics.sqlite3, "connect", side_effect=connect):
            report = diagnostics.diagnose_database(self.database)
        self.assertEqual(report["status"], "metadata_checked", report)
        self.assertEqual(report["scope"], "metadata_only")
        checks = [statement for statement in statements if "quick_check" in statement.lower()]
        self.assertEqual(len(checks), 3)
        for statement in checks:
            self.assertTrue(any(name in statement for name in ("configuracao", "fontes", "lotes")), statement)
        normalized = ["".join(statement.lower().split()) for statement in statements]
        self.assertFalse(any("count(*)fromregistros" in statement for statement in normalized))
        self.assertFalse(any("select*fromregistros" in statement for statement in normalized))
        self.assertFalse(any(statement.startswith(("insert", "update", "delete", "vacuum", "reindex")) for statement in normalized))
        self.assertEqual(self.digest(self.database), before)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertTrue(Path(report["report_path"]).is_file())
        self.assertNotIn("FICTIONAL PRIVATE PAYLOAD", json.dumps(report))

    def test_actual_corruption_is_reported_without_reading_or_printing_payload_values(self):
        from leitor_dados import acervo_diagnostics as diagnostics
        self.corrupt_records_page()
        before = self.digest(self.database)
        report = diagnostics.diagnose_database(self.database, check="full", max_errors=1)
        self.assertEqual(report["status"], "issues", report)
        messages = [message for check in report["checks"] for message in check["messages"]]
        self.assertTrue(messages)
        self.assertTrue(any("page" in message.lower() or "tree" in message.lower() for message in messages), messages)
        self.assertNotIn("FICTIONAL PRIVATE PAYLOAD", json.dumps(report))
        self.assertEqual(self.digest(self.database), before)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertFalse((self.root / "SALVOS").exists())

    def test_valid_metadata_does_not_bless_a_corrupt_records_tree(self):
        from leitor_dados import acervo_diagnostics as diagnostics
        self.corrupt_records_page()
        before = self.digest(self.database)
        report = diagnostics.diagnose_database(self.database, check="metadata")
        self.assertEqual(report["status"], "metadata_checked", report)
        self.assertEqual(report["scope"], "metadata_only")
        self.assertNotIn("registros", [check["table"] for check in report["checks"]])
        self.assertEqual(self.digest(self.database), before)
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection:
            self.assertEqual(connection.execute("SELECT valor FROM configuracao WHERE chave='verificada'").fetchone()[0], "-1")

    def test_engine_retains_real_check_messages_and_blocks_every_move_for_actual_corruption(self):
        self.corrupt_records_page()
        before = self.digest(self.database)
        with self.assertRaises(acervo.AcervoImportError) as caught:
            self.run_import()
        details = caught.exception.details
        self.assertEqual(details["check"], "quick_check")
        self.assertTrue(details["errors"])
        self.assertTrue(any("page" in message.lower() or "tree" in message.lower() for message in details["errors"]))
        self.assertTrue(Path(details["report"]).is_file())
        self.assertNotIn("FICTIONAL PRIVATE PAYLOAD", json.dumps(details))
        self.assertEqual(self.digest(self.database), before)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertFalse((self.root / "SALVOS").exists())
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection:
            self.assertEqual(connection.execute("SELECT valor FROM configuracao WHERE chave='verificada'").fetchone()[0], "-1")

    def test_existing_journal_prevents_diagnostic_sql_and_is_left_untouched(self):
        from leitor_dados import acervo_diagnostics as diagnostics
        journal = Path(str(self.database) + "-journal")
        journal.write_bytes(b"FICTITIOUS JOURNAL DO NOT MODIFY")
        before = {path: self.digest(path) for path in (self.database, journal)}
        with patch.object(diagnostics.sqlite3, "connect", side_effect=AssertionError("No SQL before sidecar handling")):
            report = diagnostics.diagnose_database(self.database)
        self.assertEqual(report["status"], "error", report)
        self.assertTrue(any(error.get("reason") == "sidecar_present" for error in report["errors"]), report)
        for path, digest in before.items():
            self.assertEqual(self.digest(path), digest)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_diagnostic_log_failure_does_not_mask_the_original_integrity_messages(self):
        self.corrupt_records_page()
        before = self.digest(self.database)
        with patch("leitor_dados.acervo_diagnostics.persist_report", side_effect=PermissionError(errno.EACCES, "Fictitious log permission")), self.assertRaises(
                acervo.AcervoImportError) as caught:
            self.run_import()
        self.assertTrue(caught.exception.details["errors"])
        self.assertEqual(caught.exception.details["report_error"]["errno"], errno.EACCES)
        self.assertEqual(self.digest(self.database), before)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertFalse((self.root / "SALVOS").exists())

    def test_sqlite_exception_keeps_trusted_code_without_copying_exception_arguments(self):
        native_connect = sqlite3.connect
        failure = sqlite3.DatabaseError("FICTIONAL PRIVATE PAYLOAD")
        failure.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE configuracao SET valor='-1' WHERE chave='verificada'")
            connection.commit()

        class FailedConnection(sqlite3.Connection):
            def execute(self, statement, *args, **options):
                if "quick_check" in statement.lower():
                    raise failure
                return super().execute(statement, *args, **options)

        def connect(*args, **options):
            options["factory"] = FailedConnection
            return native_connect(*args, **options)

        before = self.digest(self.database)
        with patch.object(acervo.sqlite3, "connect", side_effect=connect), self.assertRaises(acervo.AcervoImportError) as caught:
            self.run_import()
        details = caught.exception.details
        self.assertEqual(details["sqlite_primaryname"], "SQLITE_CORRUPT")
        self.assertNotIn("FICTIONAL PRIVATE PAYLOAD", json.dumps(details))
        self.assertEqual(self.digest(self.database), before)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertFalse((self.root / "SALVOS").exists())


if __name__ == "__main__":
    unittest.main()
