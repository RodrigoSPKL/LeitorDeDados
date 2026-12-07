from contextlib import closing, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts import importar_contatos as cli


class ContactCLIErrorTests(unittest.TestCase):
    def run_failure(self, error):
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(cli, "import_contacts", side_effect=error):
            with redirect_stdout(output), redirect_stderr(errors):
                status = cli.main(["--folder", "csvs-ficticios", "--output", "saida-ficticia.sqlite"])
        self.assertEqual(status, 1)
        message = output.getvalue() + errors.getvalue()
        self.assertNotIn("PRIVATE_RECORD_VALUE", message)
        self.assertNotIn("PRIVATE_TRIGGER_MESSAGE", message)
        self.assertNotIn("PRIVATE_FORGED_NAME", message)
        self.assertNotIn("SELECT PRIVATE_SQL_TEXT", message)
        self.assertNotIn("\x1b", message)
        self.assertNotIn("\x00", message)
        self.assertNotIn("\r", message)
        return message

    def crafted_error(self, code, name="PRIVATE_FORGED_NAME\x1b[2J"):
        error = sqlite3.OperationalError("PRIVATE_RECORD_VALUE; SELECT PRIVATE_SQL_TEXT; PRIVATE_TRIGGER_MESSAGE\x1b[2J\x00")
        error.sqlite_errorcode = code
        error.sqlite_errorname = name
        return error

    def test_known_primary_and_extended_error_codes_have_safe_symbolic_diagnostics(self):
        for name in ("SQLITE_FULL", "SQLITE_IOERR_READ", "SQLITE_NOMEM"):
            with self.subTest(name=name):
                code = getattr(sqlite3, name)
                message = self.run_failure(self.crafted_error(code))
                self.assertIn(name, message)
                self.assertIn(str(code), message)

    def test_valid_code_does_not_trust_even_plausible_forged_symbolic_name(self):
        error = self.crafted_error(sqlite3.SQLITE_FULL, name="SQLITE_PRIVATE_FORGED_NAME")
        message = self.run_failure(error)
        self.assertIn("SQLITE_FULL", message)
        self.assertNotIn("SQLITE_PRIVATE_FORGED_NAME", message)

    def test_missing_sqlite_attributes_have_safe_fallback_without_private_args(self):
        error = sqlite3.DatabaseError("PRIVATE_RECORD_VALUE; SELECT PRIVATE_SQL_TEXT; PRIVATE_TRIGGER_MESSAGE\x1b[2J\x00")
        self.assertFalse(hasattr(error, "sqlite_errorcode"))
        message = self.run_failure(error)
        self.assertIn("SQLite", message)
        self.assertTrue(message.strip())

    def test_invalid_error_code_attributes_cannot_inject_diagnostic_text(self):
        for code in ("13; PRIVATE_RECORD_VALUE\x1b[2J", None, True, {"PRIVATE_RECORD_VALUE": 13}):
            with self.subTest(code_type=type(code).__name__):
                message = self.run_failure(self.crafted_error(code))
                self.assertNotIn("SQLITE_FULL", message)

    def test_real_disk_full_error_from_max_page_count_is_reported_with_sqlite_code(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "limite-ficticio.sqlite"
            with closing(sqlite3.connect(database)) as connection:
                connection.execute("PRAGMA page_size=4096")
                connection.execute("CREATE TABLE ficticio(valor BLOB)")
                connection.commit()
                pages = connection.execute("PRAGMA page_count").fetchone()[0]
                connection.execute(f"PRAGMA max_page_count={pages}")
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    connection.execute("INSERT INTO ficticio VALUES (?)", (b"PRIVATE_RECORD_VALUE" * 1000,))
                error = caught.exception
                self.assertEqual(error.sqlite_errorcode, sqlite3.SQLITE_FULL)
                message = self.run_failure(error)
                self.assertIn("SQLITE_FULL", message)
                self.assertIn(str(sqlite3.SQLITE_FULL), message)


if __name__ == "__main__":
    unittest.main()
