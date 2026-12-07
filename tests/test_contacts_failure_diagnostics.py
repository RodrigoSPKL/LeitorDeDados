import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch

from leitor_dados import contacts_import as importer


class ContactFailureDiagnosticsTests(unittest.TestCase):
    def error(self, code=sqlite3.SQLITE_FULL):
        error = sqlite3.OperationalError("PRIVATE_RECORD_VALUE; SELECT PRIVATE_SQL_TEXT; PRIVATE_TRIGGER_MESSAGE\x1b[2J")
        error.sqlite_errorcode = code
        error.sqlite_errorname = "PRIVATE_FORGED_NAME\x1b[2J"
        return error

    def test_sql_failure_emits_phase_and_trusted_codes_without_source_content(self):
        connection, events = Mock(), []
        failure = self.error(sqlite3.SQLITE_IOERR_READ)
        with self.assertRaises(sqlite3.OperationalError) as caught:
            with importer._sql_progress(connection, events.append, "deduplicating", table="telefones", source_rows=2):
                raise failure
        self.assertIs(caught.exception, failure)
        event = next(event for event in events if event["stage"] == "sqlite_error")
        self.assertEqual(event["operation"], "deduplicating")
        self.assertEqual(event["table"], "telefones")
        self.assertEqual(event["source_rows"], 2)
        self.assertEqual(event["sqlite_errorcode"], sqlite3.SQLITE_IOERR_READ)
        self.assertEqual(event["sqlite_errorname"], "SQLITE_IOERR_READ")
        self.assertEqual(event["sqlite_primarycode"], sqlite3.SQLITE_IOERR)
        self.assertEqual(event["sqlite_primaryname"], "SQLITE_IOERR")
        serialized = json.dumps(events, ensure_ascii=False)
        for private in ("PRIVATE_RECORD_VALUE", "PRIVATE_SQL_TEXT", "PRIVATE_TRIGGER_MESSAGE", "PRIVATE_FORGED_NAME", "\x1b"):
            self.assertNotIn(private, serialized)
        connection.set_progress_handler.assert_called_with(None, 0)

    def test_diagnostic_callback_failure_cannot_replace_original_sqlite_error(self):
        failure = self.error()

        def broken_log(event):
            if event["stage"] == "sqlite_error":
                raise RuntimeError("diagnostic destination unavailable")

        with self.assertRaises(sqlite3.OperationalError) as caught:
            with importer._sql_progress(Mock(), broken_log, "deduplicating", table="telefones"):
                raise failure
        self.assertIs(caught.exception, failure)

    def test_progress_handler_reset_failure_preserves_original_sqlite_error(self):
        failure, connection = self.error(), Mock()

        def reset_fails(callback, interval):
            if callback is None:
                raise sqlite3.OperationalError("PRIVATE_CLEANUP_FAILURE")

        connection.set_progress_handler.side_effect = reset_fails
        with self.assertRaises(sqlite3.OperationalError) as caught:
            with importer._sql_progress(connection, None, "deduplicating"):
                raise failure
        self.assertIs(caught.exception, failure)

    def test_progress_handler_reset_failure_is_not_hidden_after_success(self):
        failure, connection = sqlite3.OperationalError("PRIVATE_CLEANUP_FAILURE"), Mock()

        def reset_fails(callback, interval):
            if callback is None:
                raise failure

        connection.set_progress_handler.side_effect = reset_fails
        with self.assertRaises(sqlite3.OperationalError) as caught:
            with importer._sql_progress(connection, None, "deduplicating"):
                pass
        self.assertIs(caught.exception, failure)

    def test_handled_caller_exception_does_not_hide_new_progress_reset_failure(self):
        failure, connection = self.error(), Mock()

        def reset_fails(callback, interval):
            if callback is None:
                raise failure

        connection.set_progress_handler.side_effect = reset_fails
        try:
            raise ValueError("already handled by caller")
        except ValueError:
            with self.assertRaises(sqlite3.OperationalError) as caught:
                with importer._sql_progress(connection, None, "deduplicating"):
                    pass
            self.assertIs(caught.exception, failure)

    def test_handled_caller_exception_does_not_hide_new_temporary_connection_close_failure(self):
        failure, connection = self.error(), Mock()
        path = Path.cwd().resolve()
        connection.execute.return_value.fetchone.side_effect = [None, (str(path),)]
        connection.close.side_effect = failure
        with patch.object(importer.sqlite3, "connect", return_value=connection):
            try:
                raise ValueError("already handled by caller")
            except ValueError:
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    with importer._temporary_directory(path):
                        pass
                self.assertIs(caught.exception, failure)
        connection.close.assert_called_once()

    def test_transaction_rollback_failure_cannot_replace_original_sqlite_error(self):
        failure, connection = self.error(), Mock()
        connection.rollback.side_effect = sqlite3.OperationalError("PRIVATE_ROLLBACK_FAILURE")
        with self.assertRaises(sqlite3.OperationalError) as caught:
            with importer._transaction(connection):
                raise failure
        self.assertIs(caught.exception, failure)
        connection.rollback.assert_called_once()

    def test_commit_error_survives_secondary_rollback_error(self):
        failure, connection = self.error(), Mock()
        connection.commit.side_effect = failure
        connection.rollback.side_effect = sqlite3.OperationalError("PRIVATE_ROLLBACK_FAILURE")
        with self.assertRaises(sqlite3.OperationalError) as caught:
            with importer._transaction(connection):
                pass
        self.assertIs(caught.exception, failure)
        connection.rollback.assert_called_once()


if __name__ == "__main__":
    unittest.main()
