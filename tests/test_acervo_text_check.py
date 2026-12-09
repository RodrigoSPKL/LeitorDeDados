"""Bounded replay never rewrites old checkpoints, sources or record pages."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from leitor_dados.acervo_import import APPLICATION_ID, _signature
from leitor_dados.acervo_readers import read_source
from leitor_dados.acervo_text_check import check_pending_text


PROJECT = Path(__file__).resolve().parents[1]


class AcervoTextCheckTests(unittest.TestCase):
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
                               "assinatura TEXT,estado TEXT,checkpoint TEXT,linhas INTEGER)")
            connection.execute("CREATE TABLE registros(id INTEGER PRIMARY KEY,dados TEXT)")
            connection.execute("INSERT INTO registros VALUES(1,'PRIVATE RECORD MUST NOT BE READ')")
            connection.commit()

    def source(self, source_id, name, content, kind, checkpoint=None, confirmed=0):
        path = self.root / name
        path.write_bytes(content)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("INSERT INTO fontes VALUES(?,?,?,?,?,?,?)",
                               (source_id, name, kind, json.dumps(_signature(path)), "importando",
                                json.dumps(checkpoint) if checkpoint else None, confirmed))
            connection.commit()
        return path

    def test_saved_text_cookie_checks_only_tail_and_leaves_corrupt_records_tree_untouched(self):
        content = b"COMMITTED FIRST\nCOMMITTED SECOND\nSAME\nSAME\nTAIL\n"
        path = self.source(1, "private-text.txt", content, "text")
        with closing(read_source(path, kind="text")) as reader:
            next(reader)
            saved = next(reader).checkpoint
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE fontes SET checkpoint=?,linhas=2 WHERE id=1", (json.dumps(saved),))
            page = connection.execute("SELECT rootpage FROM sqlite_schema WHERE name='registros'").fetchone()[0]
            size = connection.execute("PRAGMA page_size").fetchone()[0]
            connection.commit()
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
        original = self.database.read_bytes()
        report = check_pending_text(self.database)
        self.assertEqual(report["status"], "tails_complete", report)
        self.assertEqual(report["sources"][0]["records_examined"], 3)
        self.assertTrue(report["sources"][0]["checkpoint_reused"])
        self.assertEqual(report["sources"][0]["checkpoint_rows"], 2)
        self.assertEqual(report["records_written"], 0)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(path.read_bytes(), content)

    def test_utf8_tail_failure_has_effective_codec_and_bounded_bytes_without_payload(self):
        content = b"COMMITTED\n" + b"A" * 300000 + b"\nPRIVATE BAD BYTE \x81\n"
        path = self.source(1, "private-text.txt", content, "text")
        with closing(read_source(path, kind="text")) as reader:
            checkpoint = next(reader).checkpoint
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE fontes SET checkpoint=?,linhas=1 WHERE id=1", (json.dumps(checkpoint),))
            connection.commit()
        original = self.database.read_bytes()
        report = check_pending_text(self.database)
        entry = report["sources"][0]
        self.assertEqual(entry["status"], "failed", entry)
        self.assertEqual(entry["invalid_byte_hex"], "81")
        self.assertEqual(entry["selected_encoding"], "utf-8-sig")
        self.assertEqual(entry["decode_position_scope"], "decoder_buffer")
        self.assertNotIn("PRIVATE", json.dumps(report))
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(path.read_bytes(), content)

    def test_initial_auto_decode_failure_identifies_cp1252_without_silent_replacement(self):
        path = self.source(1, "private-text.txt", b"PRIVATE \x81\n", "text")
        before = path.read_bytes(), self.database.read_bytes()
        entry = check_pending_text(self.database)["sources"][0]
        self.assertEqual(entry["selected_encoding"], "cp1252")
        self.assertEqual(entry["worker_error"]["reason"], "unicode_decode_error")
        self.assertEqual(entry["invalid_byte_hex"], "81")
        self.assertEqual(before, (path.read_bytes(), self.database.read_bytes()))

    def test_csv_syntax_failure_has_classified_reason_and_no_record_or_header_text(self):
        self.source(1, "private-data.csv", b'PRIVATE_HEADER,note\n001,ok\n002,"PRIVATE_UNCLOSED\n', "csv")
        report = check_pending_text(self.database)
        entry = report["sources"][0]
        self.assertEqual(entry["status"], "failed", entry)
        self.assertEqual(entry["worker_error"]["csv_reason"], "unexpected_end")
        self.assertEqual(entry["records_examined"], 1)
        self.assertNotIn("PRIVATE", json.dumps(report))

    def test_clean_window_is_not_reported_as_complete(self):
        self.source(1, "private-data.csv", b"code,note\n001,a\n002,b\n003,c\n", "csv")
        report = check_pending_text(self.database, max_records=2)
        self.assertEqual(report["status"], "window_checked")
        self.assertEqual((report["windows"], report["completed_tails"]), (1, 0))
        self.assertEqual(report["sources"][0]["records_examined"], 2)

    def test_changed_source_fails_before_consuming_records(self):
        path = self.source(1, "private-text.txt", b"BEFORE\n", "text")
        path.write_bytes(b"AFTER CONTENT CHANGED\n")
        before = self.database.read_bytes()
        entry = check_pending_text(self.database)["sources"][0]
        self.assertEqual((entry["status"], entry["reason"], entry["records_examined"]),
                         ("failed", "source_changed", 0))
        self.assertEqual(self.database.read_bytes(), before)

    def test_real_cli_reports_only_counts_and_technical_fields(self):
        source = self.source(1, "PRIVATE-file.txt", b"PRIVATE BODY \x81\n", "text")
        original = self.database.read_bytes(), source.read_bytes()
        result = subprocess.run([sys.executable, str(PROJECT / "scripts/verificar_textos_acervo.py"),
                                 "--database", str(self.database)], capture_output=True, text=True,
                                cwd=self.root.parent, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(report["stage"], "text_check_complete")
        self.assertEqual(report["failed"], 1)
        self.assertNotIn("PRIVATE", result.stdout + result.stderr)
        self.assertEqual(original, (self.database.read_bytes(), source.read_bytes()))

    def test_malformed_counter_is_refused_before_any_source_event_can_echo_it(self):
        self.source(1, "private-text.txt", b"ORIGINAL\n", "text")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE fontes SET linhas='PRIVATE INVALID COUNTER'")
            connection.commit()
        events = []
        with self.assertRaises(ValueError):
            check_pending_text(self.database, progress=events.append)
        self.assertNotIn("PRIVATE", json.dumps(events))


if __name__ == "__main__":
    unittest.main()
