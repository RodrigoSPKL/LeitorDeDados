"""Rebuild fictitious archives outside their source tree without touching old work."""
from collections import Counter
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


PROJECT = Path(__file__).resolve().parents[1]


class AcervoExternalOutputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name).resolve()
        self.root = self.parent / "Fictitious archive"
        self.root.mkdir()
        self.output_folder = self.parent / "Fictitious rebuild"
        self.output_folder.mkdir()
        self.database = self.output_folder / "rebuilt.sqlite"
        self.canonical = self.root / (self.root.name + ".sqlite")

    def source(self, name, contents):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def run_import(self, **options):
        defaults = {"database": self.database, "batch_size": 2, "batch_mib": 4,
                    "cache_mib": 16, "move_sources": False}
        return acervo.import_archive(self.root, **{**defaults, **options})

    def query(self, statement, parameters=(), *, database=None):
        target = database or self.database
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(statement, parameters).fetchall()

    def assert_valid_rows(self, expected):
        self.assertEqual(self.query("SELECT id FROM registros ORDER BY id"),
                         [(number,) for number in range(1, expected + 1)])
        self.assertEqual(self.query("PRAGMA quick_check"), [("ok",)])

    def test_external_rebuild_excludes_old_invalid_database_and_every_sidecar_without_changing_them(self):
        untouched = {self.canonical: b"FICTIONAL INVALID SQLITE CONTENTS"}
        for suffix in ("-journal", "-wal", "-shm"):
            untouched[Path(str(self.canonical) + suffix)] = ("FICTIONAL " + suffix).encode("ascii")
        for path, payload in untouched.items():
            path.write_bytes(payload)
        text = self.source("notes.txt", b"REPEATED\nREPEATED\n")
        csv = self.source("table.csv", b"code|label\n001|FICTITIOUS\n001|FICTITIOUS\n")
        untouched.update({text: text.read_bytes(), csv: csv.read_bytes()})
        real_sync = acervo._sync_directory
        with patch.object(acervo, "_sync_directory", wraps=real_sync) as sync:
            report = self.run_import()
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["files_loaded"], 2)
        self.assertEqual(report["files_moved"], 0)
        self.assert_valid_rows(4)
        self.assertEqual({name for (name,) in self.query("SELECT caminho FROM fontes")},
                         {"notes.txt", "table.csv"})
        self.assertEqual(self.query("SELECT valor FROM configuracao WHERE chave='raiz'"),
                         [(str(self.root),)])
        self.assertEqual(sorted(Counter(data for (data,) in self.query("SELECT dados FROM registros")).values()),
                         [2, 2])
        for path, contents in untouched.items():
            self.assertEqual(path.read_bytes(), contents, str(path))
        self.assertFalse((self.root / "SALVOS").exists())
        self.assertIn(self.output_folder, [call.args[0] for call in sync.call_args_list],
                      "Creation must persist the new database's external directory entry")

    def test_external_rebuild_resumes_real_process_exit_without_repeating_duplicate_occurrences(self):
        source = self.source("notes.txt", b"SAME\nSAME\nTHIRD\nFOURTH\nFIFTH\n")
        original = source.read_bytes()
        program = """
import os, sys
from leitor_dados.acervo_import import import_archive
def event(value):
    if value.get('stage') == 'rows_committed':
        os._exit(77)
import_archive(sys.argv[1], database=sys.argv[2], batch_size=2,
               batch_mib=4, cache_mib=16, move_sources=False, progress=event)
"""
        result = subprocess.run([sys.executable, "-c", program, str(self.root), str(self.database)],
                                cwd=PROJECT, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 77, result.stderr)
        prefix = self.query("SELECT id,dados FROM registros ORDER BY id")
        self.assertEqual(len(prefix), 2)
        self.assertEqual(source.read_bytes(), original)
        report = self.run_import()
        self.assertEqual(report["status"], "complete", report)
        self.assert_valid_rows(5)
        rows = self.query("SELECT id,dados FROM registros ORDER BY id")
        self.assertEqual(rows[:len(prefix)], prefix)
        self.assertEqual([json.loads(data)["texto"] for _, data in rows],
                         ["SAME", "SAME", "THIRD", "FOURTH", "FIFTH"])
        self.assertEqual(source.read_bytes(), original)
        again = self.run_import()
        self.assertEqual(again["rows"], 5)
        self.assertEqual(self.query("SELECT id,dados FROM registros ORDER BY id"), rows)
        self.assertFalse(self.canonical.exists())

    def test_cli_external_output_preserves_the_invalid_old_database_and_source_files(self):
        old_contents = b"FICTIONAL INVALID OLD DATABASE FOR CLI TEST"
        self.canonical.write_bytes(old_contents)
        source = self.source("notes.txt", b"CLI DUPLICATE\nCLI DUPLICATE\n")
        command = [sys.executable, "-X", "faulthandler",
                   str(PROJECT / "scripts/importar_acervo.py"),
                   "--folder", str(self.root), "--database", str(self.database),
                   "--batch-size", "2", "--batch-mib", "4", "--cache-mib", "16",
                   "--encoding", "auto", "--manter-fontes"]
        result = subprocess.run(command, cwd=self.parent, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(report["database"], str(self.database))
        self.assertEqual(report["files_moved"], 0)
        self.assert_valid_rows(2)
        self.assertEqual(self.canonical.read_bytes(), old_contents)
        self.assertEqual(source.read_bytes(), b"CLI DUPLICATE\nCLI DUPLICATE\n")
        self.assertFalse((self.root / "SALVOS").exists())

    def test_foreign_existing_output_is_preserved_and_sources_do_not_move(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE foreign_fixture(value TEXT)")
            connection.execute("INSERT INTO foreign_fixture VALUES ('FICTITIOUS PRESERVED VALUE')")
            connection.commit()
        original = self.database.read_bytes()
        source = self.source("source.txt", b"FICTITIOUS SOURCE\n")
        with self.assertRaises((ValueError, sqlite3.Error)):
            self.run_import()
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(source.read_bytes(), b"FICTITIOUS SOURCE\n")
        self.assertFalse(self.canonical.exists())

    def test_another_source_root_cannot_resume_the_same_output(self):
        source = self.source("source.txt", b"FIRST FICTITIOUS SOURCE\n")
        self.run_import()
        original_database = self.database.read_bytes()
        another_root = self.parent / "Another fictitious archive"
        another_root.mkdir()
        other_source = another_root / "other.txt"
        other_source.write_bytes(b"UNRELATED FICTITIOUS SOURCE\n")
        with self.assertRaises((ValueError, sqlite3.Error)):
            acervo.import_archive(another_root, database=self.database, move_sources=False,
                                 batch_size=2, batch_mib=4, cache_mib=16)
        self.assertEqual(self.database.read_bytes(), original_database)
        self.assertEqual(source.read_bytes(), b"FIRST FICTITIOUS SOURCE\n")
        self.assertEqual(other_source.read_bytes(), b"UNRELATED FICTITIOUS SOURCE\n")
        self.assert_valid_rows(1)

    def test_noncanonical_output_inside_source_tree_and_missing_external_parent_are_rejected(self):
        source = self.source("source.txt", b"UNCHANGED FICTITIOUS SOURCE\n")
        inner = self.root / "nested"
        inner.mkdir()
        candidates = (self.root / "other.sqlite", inner / "rebuilt.sqlite",
                      self.parent / "missing-output" / "rebuilt.sqlite")
        for target in candidates:
            with self.subTest(target=target):
                with self.assertRaises((ValueError, OSError)):
                    self.run_import(database=target)
                self.assertFalse(target.exists())
                self.assertFalse(self.canonical.exists())
                self.assertEqual(source.read_bytes(), b"UNCHANGED FICTITIOUS SOURCE\n")
        self.assertFalse((self.parent / "missing-output").exists())

    def test_explicit_canonical_output_keeps_the_default_supported_behavior(self):
        source = self.source("source.txt", b"CANONICAL FICTITIOUS SOURCE\n")
        report = self.run_import(database=self.canonical)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.query("SELECT dados FROM registros", database=self.canonical),
                         [(json.dumps({"texto": "CANONICAL FICTITIOUS SOURCE"},
                                      ensure_ascii=False, separators=(",", ":")),)])
        self.assertEqual(source.read_bytes(), b"CANONICAL FICTITIOUS SOURCE\n")
        self.assertFalse(self.database.exists())

    def test_destination_lock_blocks_another_import_before_output_is_created(self):
        source = self.source("source.txt", b"LOCKED FICTITIOUS SOURCE\n")
        with acervo._lock(self.output_folder / acervo.LOCK_NAME):
            with self.assertRaises((ValueError, OSError)):
                self.run_import()
        self.assertFalse(self.database.exists())
        self.assertEqual(source.read_bytes(), b"LOCKED FICTITIOUS SOURCE\n")
        self.assertFalse((self.root / "SALVOS").exists())

    def test_original_source_lock_still_blocks_external_output(self):
        source = self.source("source.txt", b"LOCKED FICTITIOUS SOURCE\n")
        with acervo._lock(self.root / acervo.LOCK_NAME):
            with self.assertRaises((ValueError, OSError)):
                self.run_import()
        self.assertFalse(self.database.exists())
        self.assertEqual(source.read_bytes(), b"LOCKED FICTITIOUS SOURCE\n")


if __name__ == "__main__":
    unittest.main()
