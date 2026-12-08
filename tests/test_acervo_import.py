"""Append-only import, durable checkpoints and source relocation with fictitious data."""
from collections import Counter
from contextlib import closing
import csv
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from leitor_dados import acervo_import as acervo
from leitor_dados.acervo_types import AcervoReadError, SourceRecord


PROJECT = Path(__file__).resolve().parents[1]


class AcervoImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name).resolve()
        self.root = self.parent / "Acervo Ficticio"
        self.root.mkdir()

    @property
    def database(self):
        return self.root / (self.root.name + ".sqlite")

    def source(self, name, contents):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def run_import(self, **options):
        defaults = {"batch_size": 3, "batch_mib": 4, "cache_mib": 16}
        return acervo.import_archive(self.root, **{**defaults, **options})

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(sql, parameters).fetchall()

    def saved_files(self):
        candidates = [path for path in self.root.iterdir() if path.is_dir() and path.name.casefold() == "salvos"]
        folder = candidates[0] if candidates else self.root / "SALVOS"
        return {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()} if folder.exists() else {}

    def assert_rows_and_ids(self, expected):
        rows = self.query("SELECT id FROM registros ORDER BY id")
        self.assertEqual([row[0] for row in rows], list(range(1, expected + 1)))
        self.assertEqual(self.query("PRAGMA quick_check"), [("ok",)])

    def test_all_duplicate_occurrences_get_ids_and_rerun_does_not_reimport_saved_sources(self):
        same = b"codigo,nome\n00001,EXEMPLO FICTICIO\n00001,EXEMPLO FICTICIO\n"
        originals = {"one.csv": same, "two.csv": same, "notes.txt": b"REPETIDO\nREPETIDO\n"}
        for name, payload in originals.items():
            self.source(name, payload)
        first = self.run_import()
        self.assertFalse(first.get("failures"), first)
        self.assert_rows_and_ids(6)
        payloads = Counter(row[0] for row in self.query("SELECT dados FROM registros"))
        self.assertIn(4, payloads.values())
        self.assertIn(2, payloads.values())
        self.assertCountEqual(self.saved_files().values(), originals.values())
        self.assertTrue(all(not (self.root / name).exists() for name in originals))
        second = self.run_import()
        self.assertFalse(second.get("failures"), second)
        self.assert_rows_and_ids(6)
        self.assertCountEqual(self.saved_files().values(), originals.values())

    def test_existing_backup_and_saved_folder_are_excluded_and_pending_archives_stay_original(self):
        backup = self.source("backup/private.csv", b"code\nDO NOT IMPORT\n")
        old_saved = self.source("SALVOS/previous.txt", b"previous unrelated saved file\n")
        zip_file = self.source("pending.zip", b"PK\x03\x04incomplete fictional archive")
        seven = self.source("pending.7z", b"7z\xbc\xaf\x27\x1cfictional archive")
        ordinary = self.source("ready.txt", b"READY\n")
        report = self.run_import()
        self.assertEqual(report["status"], "partial")
        self.assertEqual(len(report.get("pending_archives", [])), 2)
        self.assert_rows_and_ids(1)
        self.assertEqual(backup.read_bytes(), b"code\nDO NOT IMPORT\n")
        self.assertEqual(old_saved.read_bytes(), b"previous unrelated saved file\n")
        self.assertTrue(zip_file.exists())
        self.assertTrue(seven.exists())
        self.assertFalse(ordinary.exists())

    def test_binary_chunks_and_empty_file_survive_in_the_database_and_in_saved_folder(self):
        binary = bytes(range(256)) * (32768 + 1)
        self.source("picture.jpg", binary)
        self.source("empty.bin", b"")
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        rows = self.query("SELECT f.caminho,r.conteudo FROM registros r JOIN fontes f ON f.id=r.fonte_id ORDER BY r.id")
        actual = {}
        for name, payload in rows:
            actual.setdefault(name, bytearray()).extend(payload or b"")
        self.assertEqual(bytes(actual["picture.jpg"]), binary)
        self.assertIn("empty.bin", actual)
        self.assertEqual(bytes(actual["empty.bin"]), b"")
        self.assertCountEqual(self.saved_files().values(), [binary, b""])

    def test_same_basename_and_existing_saved_file_never_overwrite_each_other(self):
        prior = self.source("SALVOS/same.txt", b"PREVIOUS\n")
        self.source("one/same.txt", b"FIRST\n")
        self.source("two/same.txt", b"SECOND\n")
        first = self.run_import()
        self.assertFalse(first.get("failures"), first)
        self.assert_rows_and_ids(2)
        self.assertEqual(prior.read_bytes(), b"PREVIOUS\n")
        self.assertCountEqual(self.saved_files().values(), [b"PREVIOUS\n", b"FIRST\n", b"SECOND\n"])
        destinations = self.query("SELECT destino FROM fontes")
        self.assertEqual(len(set(destinations)), 2)
        saved = self.saved_files()
        self.run_import()
        self.assertEqual(self.saved_files(), saved)
        self.assert_rows_and_ids(2)

    def test_foreign_database_is_preserved_before_sources_can_be_moved(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE unrelated(value TEXT)")
            connection.execute("INSERT INTO unrelated VALUES ('FICTIONAL ORIGINAL DATABASE')")
            connection.commit()
        original = self.database.read_bytes()
        source = self.source("data.txt", b"SOURCE\n")
        with self.assertRaises((ValueError, sqlite3.Error)):
            self.run_import()
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(source.read_bytes(), b"SOURCE\n")

    def test_text_sql_and_code_are_stored_without_execution(self):
        sql = b"CREATE TABLE attacker_owned(value TEXT);\nINSERT INTO attacker_owned VALUES ('FICTIONAL');\n"
        self.source("dump.sql", sql)
        self.source("example.php", b"<?php echo 'FICTIONAL SOURCE ONLY'; ?>\n")
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        names = {name for (name,) in self.query("SELECT name FROM sqlite_schema WHERE type='table'")}
        self.assertNotIn("attacker_owned", names)
        contents = "\n".join(str(json.loads(value)) for (value,) in self.query("SELECT dados FROM registros"))
        self.assertIn("CREATE TABLE attacker_owned", contents)
        self.assertIn("<?php", contents)
        self.assertCountEqual(self.saved_files().values(), [sql, b"<?php echo 'FICTIONAL SOURCE ONLY'; ?>\n"])

    def test_failed_source_is_not_moved_and_does_not_block_an_independent_valid_file(self):
        broken = self.source("broken.csv", b"code,name\n\"unterminated quoted field\n")
        self.source("valid.txt", b"VALID\n")
        report = self.run_import()
        self.assertEqual(report["status"], "partial")
        self.assertTrue(report.get("failures"), report)
        self.assertTrue(broken.exists())
        self.assertFalse((self.root / "valid.txt").exists())
        self.assertIn(b"VALID\n", self.saved_files().values())
        self.assertEqual(self.query("SELECT COUNT(*) FROM registros"), [(1,)])

    def test_read_only_mode_keeps_sources_and_a_later_run_can_relocate_them(self):
        original = self.source("source.txt", b"PRESERVE\nPRESERVE\n")
        report = self.run_import(move_sources=False)
        self.assertFalse(report.get("failures"), report)
        self.assertTrue(original.exists())
        self.assert_rows_and_ids(2)
        self.run_import(move_sources=True)
        self.assertFalse(original.exists())
        self.assert_rows_and_ids(2)
        self.assertIn(b"PRESERVE\nPRESERVE\n", self.saved_files().values())

    def test_new_distinct_source_after_completion_is_appended_even_if_content_repeats(self):
        self.source("first.txt", b"REPEAT\n")
        self.run_import()
        self.source("later.txt", b"REPEAT\n")
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        self.assert_rows_and_ids(2)

    def test_source_changed_after_a_committed_batch_is_not_moved_or_silently_resumed(self):
        source = self.source("source.txt", b"ONE\nTWO\nTHREE\nFOUR\nFIVE\n")
        changed = False

        def modify(event):
            nonlocal changed
            if event.get("stage") == "rows_committed" and not changed:
                changed = True
                with source.open("ab") as stream:
                    stream.write(b"CHANGED\n")

        report = self.run_import(progress=modify)
        self.assertTrue(changed)
        self.assertEqual(report["status"], "partial")
        self.assertTrue(source.exists())
        self.assertNotIn(source.read_bytes(), self.saved_files().values())
        before = self.query("SELECT id,dados FROM registros ORDER BY id")
        try:
            report = self.run_import()
        except (ValueError, OSError):
            report = None
        if report is not None:
            self.assertTrue(report.get("failures"), report)
        self.assertEqual(self.query("SELECT id,dados FROM registros ORDER BY id"), before)

    def test_destination_created_after_move_plan_is_not_overwritten(self):
        source = self.source("source.txt", b"ORIGINAL\n")
        occupied = []

        def collide(event):
            if event.get("stage") == "before_source_move" and not occupied:
                relative = self.query("SELECT destino FROM fontes WHERE caminho='source.txt'")[0][0]
                target = self.root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"DESTINATION CREATED BY ANOTHER PROCESS\n")
                occupied.append(target)

        try:
            report = self.run_import(progress=collide)
        except (ValueError, OSError):
            report = None
        self.assertEqual(len(occupied), 1)
        self.assertEqual(occupied[0].read_bytes(), b"DESTINATION CREATED BY ANOTHER PROCESS\n")
        self.assertEqual(source.read_bytes(), b"ORIGINAL\n")
        self.assert_rows_and_ids(1)
        if report is not None:
            self.assertEqual(report["status"], "partial")

    def crash_and_resume(self, stage):
        original = self.source("source.txt", b"SAME\nSAME\nTHREE\nFOUR\nFIVE\n")
        contents = original.read_bytes()
        code = """
import os,sys
from leitor_dados.acervo_import import import_archive
def event(value):
    if value.get('stage') == sys.argv[2]:
        os._exit(77)
import_archive(sys.argv[1],batch_size=2,batch_mib=4,cache_mib=16,progress=event)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.root), stage], cwd=PROJECT,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 77, result.stderr)
        if stage == "source_renamed":
            self.assertFalse(original.exists())
            self.assertIn(contents, self.saved_files().values())
        else:
            self.assertEqual(original.read_bytes(), contents)
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        self.assert_rows_and_ids(5)
        self.assertFalse(original.exists())
        self.assertCountEqual(self.saved_files().values(), [contents])
        saved = self.saved_files()
        self.run_import()
        self.assert_rows_and_ids(5)
        self.assertEqual(self.saved_files(), saved)

    def test_real_process_exit_after_a_committed_batch_resumes_without_repeating_occurrences(self):
        self.crash_and_resume("rows_committed")

    def test_real_process_exit_before_planned_move_resumes_without_importing_again(self):
        self.crash_and_resume("before_source_move")

    def test_real_process_exit_after_rename_before_checkpoint_recovers_the_saved_source(self):
        self.crash_and_resume("source_renamed")

    def test_payload_budget_checkpoint_resumes_every_record_after_process_exit(self):
        line = "\u00e1" * 900000
        source = self.source("large.txt", ((line + "\n") * 5).encode("utf-8"))
        original = source.read_bytes()
        code = """
import os,sys
from leitor_dados.acervo_import import import_archive
def event(value):
    if value.get('stage') == 'rows_committed':
        os._exit(77)
import_archive(sys.argv[1],batch_size=100000,batch_mib=4,cache_mib=16,progress=event)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.root)], cwd=PROJECT,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 77, result.stderr)
        committed = self.query("SELECT COUNT(*) FROM registros")[0][0]
        self.assertGreater(committed, 0)
        self.assertLess(committed, 5)
        self.assertEqual(source.read_bytes(), original)
        report = self.run_import(batch_size=100000)
        self.assertFalse(report.get("failures"), report)
        self.assert_rows_and_ids(5)
        for (data,) in self.query("SELECT dados FROM registros ORDER BY id"):
            self.assertEqual(json.loads(data), {"texto": line})
        self.assertCountEqual(self.saved_files().values(), [original])

    def test_utf16_csv_multiline_records_keep_literal_values_and_ids_after_real_process_exit(self):
        values = [("0001", "\u00c1rvore", "primeira linha\r\nsegunda linha"),
                  ("0001", "\u00c1rvore", "primeira linha\r\nsegunda linha"),
                  ("0002", "Caf\u00e9", 'texto com | e "aspas"'),
                  ("0003", "Exemplo", "\u00faltima linha")]
        text = io.StringIO(newline="")
        writer = csv.writer(text, delimiter="|", lineterminator="\r\n")
        writer.writerow(("codigo", "nome", "nota"))
        writer.writerows(values)
        original = text.getvalue().encode("utf-16")
        source = self.source("multiline.csv", original)
        code = """
import os,sys
from leitor_dados.acervo_import import import_archive
def event(value):
    if value.get('stage') == 'rows_committed':
        os._exit(77)
import_archive(sys.argv[1],batch_size=2,batch_mib=4,cache_mib=16,progress=event)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.root)], cwd=PROJECT,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertEqual(source.read_bytes(), original)
        prefix = self.query("SELECT id,dados FROM registros ORDER BY id")
        self.assertGreater(len(prefix), 0)
        self.assertLess(len(prefix), len(values))
        report = self.run_import(batch_size=2)
        self.assertFalse(report.get("failures"), report)
        self.assert_rows_and_ids(len(values))
        actual = self.query("SELECT id,dados FROM registros ORDER BY id")
        self.assertEqual(actual[:len(prefix)], prefix)
        self.assertEqual([json.loads(data) for _, data in actual],
                         [dict(zip(("codigo", "nome", "nota"), row)) for row in values])
        self.assertFalse(source.exists())
        self.assertCountEqual(self.saved_files().values(), [original])

    def test_real_hot_journal_recovers_an_uncommitted_spilled_transaction_before_resuming(self):
        contents = b"ONE\nONE\nTHREE\nFOUR\n"
        source = self.source("source.txt", contents)
        initial = self.run_import(move_sources=False)
        self.assertFalse(initial.get("failures"), initial)
        before = self.query("SELECT id,fonte_id,ordem,dados FROM registros ORDER BY id")
        code = """
import json,os,sqlite3,sys
connection=sqlite3.connect(sys.argv[1],isolation_level=None)
connection.execute('PRAGMA journal_mode=DELETE')
connection.execute('PRAGMA synchronous=FULL')
connection.execute('PRAGMA cache_size=-64')
connection.execute('PRAGMA cache_spill=ON')
connection.execute('BEGIN IMMEDIATE')
payload=json.dumps({'uncommitted_fixture':'x'*4096})
connection.executemany(
    'INSERT INTO registros(fonte_id,ordem,tabela_origem,tipo,dados,conteudo) VALUES(?,?,?,?,?,?)',
    ((1,100000+number,'fixture','registro',payload,None) for number in range(2048)))
os._exit(77)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.database)], cwd=PROJECT,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 77, result.stderr)
        journal = Path(str(self.database) + "-journal")
        self.assertTrue(journal.is_file())
        self.assertGreater(journal.stat().st_size, 512)
        with journal.open("rb") as stream:
            self.assertNotEqual(stream.read(8), bytes(8), "Spilled transaction must leave a hot journal header")
        # Do not open the database read-only before the importer: its writable
        # connection must perform SQLite's native rollback of the hot journal.
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        self.assertEqual(self.query("SELECT id,fonte_id,ordem,dados FROM registros ORDER BY id"), before)
        self.assert_rows_and_ids(4)
        self.assertFalse(journal.exists())
        self.assertFalse(source.exists())
        self.assertCountEqual(self.saved_files().values(), [contents])

    def test_many_sources_do_not_trigger_a_database_integrity_scan_after_each_file(self):
        for number in range(18):
            self.source(f"source-{number:03}.txt", b"EXEMPLO\n")
        original_connect = sqlite3.connect
        checks = []

        def observe(statement):
            compact = "".join(statement.lower().split()).replace("main.", "")
            if compact.startswith(("pragmaquick_check", "pragmaintegrity_check")):
                checks.append(statement)

        def connect(*args, **options):
            connection = original_connect(*args, **options)
            connection.set_trace_callback(observe)
            return connection

        with patch.object(acervo.sqlite3, "connect", side_effect=connect):
            report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        self.assertGreaterEqual(len(checks), 1)
        self.assertLessEqual(len(checks), 2, "An integrity scan per input file would repeatedly scan a growing database")
        self.assert_rows_and_ids(18)

    def test_large_source_commits_bounded_batches_without_a_global_deduplication_index(self):
        amount, batch_size = 5000, 500
        self.source("many.txt", b"DUPLICATE OCCURRENCE\n" * amount)
        original_connect = sqlite3.connect
        commits = 0

        def observe(statement):
            nonlocal commits
            if statement.strip().upper() == "COMMIT":
                commits += 1

        def connect(*args, **options):
            connection = original_connect(*args, **options)
            connection.set_trace_callback(observe)
            return connection

        with patch.object(acervo.sqlite3, "connect", side_effect=connect):
            report = self.run_import(batch_size=batch_size)
        self.assertFalse(report.get("failures"), report)
        self.assert_rows_and_ids(amount)
        self.assertLess(commits, 50, "Durable transactions should be per batch rather than per record")
        indexes = self.query("PRAGMA index_list(registros)")
        self.assertFalse(any(bool(row[2]) for row in indexes), "Identical records must not have a unique deduplication index")

    def test_reserved_directories_in_a_different_case_are_not_reimported(self):
        old_backup = self.source("BACKUP/private.csv", b"id\nBACKUP ONLY\n")
        old_saved = self.source("salvos/previous.txt", b"SAVED BEFORE THIS IMPORT\n")
        self.source("new.txt", b"NEW SOURCE\n")
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        self.assert_rows_and_ids(1)
        self.assertEqual(old_backup.read_bytes(), b"id\nBACKUP ONLY\n")
        self.assertEqual(old_saved.read_bytes(), b"SAVED BEFORE THIS IMPORT\n")
        self.assertCountEqual(self.saved_files().values(), [b"SAVED BEFORE THIS IMPORT\n", b"NEW SOURCE\n"])
        self.assertEqual(len([path for path in self.root.iterdir() if path.is_dir() and path.name.casefold() == "salvos"]), 1)

    def test_only_empty_original_directories_are_removed_after_sources_are_saved(self):
        self.source("one/two/deep.txt", b"DEEP\n")
        self.source("three/another.txt", b"ANOTHER\n")
        protected_empty = self.root / "backup" / "keep-empty"
        protected_empty.mkdir(parents=True)
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        self.assert_rows_and_ids(2)
        self.assertFalse((self.root / "one").exists())
        self.assertFalse((self.root / "three").exists())
        self.assertTrue(protected_empty.is_dir())
        self.assertCountEqual(self.saved_files().values(), [b"DEEP\n", b"ANOTHER\n"])

    def test_closed_sqlite_source_retains_all_duplicate_rows_and_binary_field_values(self):
        source = self.root / "source.db"
        with closing(sqlite3.connect(source)) as connection:
            connection.execute("CREATE TABLE example(documento TEXT,conteudo BLOB)")
            connection.executemany("INSERT INTO example VALUES (?,?)", [("00000000000", b"\x00\xff"), ("00000000000", b"\x00\xff")])
            connection.commit()
        original = source.read_bytes()
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        self.assert_rows_and_ids(2)
        rows = [json.loads(value) for (value,) in self.query("SELECT dados FROM registros ORDER BY id")]
        self.assertEqual(rows, [{"documento": "00000000000", "conteudo": {"$bytes_base64": "AP8="}}] * 2)
        self.assertEqual(self.query("SELECT DISTINCT tabela_origem FROM registros"), [("example",)])
        self.assertFalse(source.exists())
        self.assertIn(original, self.saved_files().values())

    def test_real_cli_runs_outside_the_data_folder_and_later_moves_without_reimporting(self):
        csv_source = self.source("data.csv", b"codigo,nome\n001,FICTICIO\n001,FICTICIO\n")
        text_source = self.source("notes.txt", b"FICTITIOUS NOTE\n")
        outside = self.parent / "outside.txt"
        outside.write_bytes(b"OUTSIDE THE CHOSEN INPUT\n")
        command = [sys.executable, str(PROJECT / "scripts/importar_acervo.py"), "--folder", str(self.root),
                   "--batch-size", "2", "--batch-mib", "4", "--cache-mib", "16"]
        first = subprocess.run(command + ["--manter-fontes"], cwd=self.parent, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr)
        first_report = json.loads(first.stdout.splitlines()[-1])
        self.assertEqual(first_report["status"], "complete")
        self.assertTrue(csv_source.exists())
        self.assertTrue(text_source.exists())
        self.assert_rows_and_ids(3)
        original_rows = self.query("SELECT id,fonte_id,ordem,dados FROM registros ORDER BY id")
        second = subprocess.run(command, cwd=self.parent, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(second.returncode, 0, second.stderr)
        second_report = json.loads(second.stdout.splitlines()[-1])
        self.assertEqual(second_report["files_moved"], 2)
        self.assertEqual(self.query("SELECT id,fonte_id,ordem,dados FROM registros ORDER BY id"), original_rows)
        self.assertFalse(csv_source.exists())
        self.assertFalse(text_source.exists())
        self.assertEqual(outside.read_bytes(), b"OUTSIDE THE CHOSEN INPUT\n")
        self.assertCountEqual(self.saved_files().values(), [b"codigo,nome\n001,FICTICIO\n001,FICTICIO\n", b"FICTITIOUS NOTE\n"])

    def test_a_failed_quick_check_prevents_every_move_and_rerun_can_recover(self):
        first = self.source("one.txt", b"ONE\nONE\n")
        second = self.source("two.txt", b"TWO\nTWO\n")
        original_connect = sqlite3.connect

        class FailedCheckConnection(sqlite3.Connection):
            def execute(self, statement, *args, **options):
                if "".join(statement.lower().split()).startswith("pragmaquick_check"):
                    return SimpleNamespace(fetchall=lambda: [("fictitious integrity failure",)])
                return super().execute(statement, *args, **options)

        def connect(*args, **options):
            options["factory"] = FailedCheckConnection
            return original_connect(*args, **options)

        with patch.object(acervo.sqlite3, "connect", side_effect=connect), self.assertRaises(ValueError):
            self.run_import()
        self.assertEqual(first.read_bytes(), b"ONE\nONE\n")
        self.assertEqual(second.read_bytes(), b"TWO\nTWO\n")
        self.assertEqual(self.saved_files(), {})
        before = self.query("SELECT id,dados FROM registros ORDER BY id")
        self.assertEqual(len(before), 4)
        report = self.run_import()
        self.assertFalse(report.get("failures"), report)
        self.assertEqual(self.query("SELECT id,dados FROM registros ORDER BY id"), before)
        self.assertCountEqual(self.saved_files().values(), [b"ONE\nONE\n", b"TWO\nTWO\n"])

    def test_memo_companion_waits_for_its_dbf_then_both_move_after_a_successful_retry(self):
        from leitor_dados import acervo_readers
        dbf = self.source("people.dbf", b"FICTIONAL DBF PLACEHOLDER")
        memo = self.source("people.fpt", b"\x00FICTIONAL MEMO BYTES\xff")
        self.source("ready.txt", b"READY\n")
        original_read = acervo_readers.read_source
        reject = True

        def reader(path, *, kind, encoding="auto", checkpoint=None, checkpoint_requested=None):
            if kind == "dbf":
                if reject:
                    raise AcervoReadError("Fictitious DBF read failure; source preserved.")
                yield SourceRecord("example", "registro", {"code": "FICTITIOUS"}, None,
                                   {"kind": "dbf", "ordinal": 1})
                yield SourceRecord("", "controle", None, None,
                                   {"kind": "dbf", "ordinal": 1, "done": True})
            else:
                yield from original_read(path, kind=kind, encoding=encoding, checkpoint=checkpoint,
                                         checkpoint_requested=checkpoint_requested)

        events = []
        with patch.object(acervo_readers, "read_source", side_effect=reader):
            first = self.run_import(progress=events.append)
            self.assertEqual(first["status"], "partial")
            self.assertTrue(dbf.exists())
            self.assertTrue(memo.exists())
            self.assertFalse((self.root / "ready.txt").exists())
            self.assertTrue(any(event.get("stage") == "source_deferred"
                                and event.get("reason") == "dbf_not_complete" for event in events))
            self.assertEqual(self.query("SELECT COUNT(*) FROM registros"), [(2,)])
            reject = False
            second = self.run_import()
        self.assertFalse(second.get("failures"), second)
        self.assert_rows_and_ids(3)
        self.assertFalse(dbf.exists())
        self.assertFalse(memo.exists())
        self.assertCountEqual(self.saved_files().values(), [b"FICTIONAL DBF PLACEHOLDER", b"\x00FICTIONAL MEMO BYTES\xff", b"READY\n"])


if __name__ == "__main__":
    unittest.main()
