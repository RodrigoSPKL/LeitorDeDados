"""Preparation checkpoints postings atomically and keeps source archives intact."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from leitor_dados import acervo_index_build as build
from leitor_dados.acervo_search_index import AcervoSearchIndex, read_index_metadata
from tests import test_acervo_browser as fixtures


class StopPreparation(Exception):
    pass


class AcervoIndexBuildTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    @property
    def output(self):
        return self.root / "fictitious-search.sqlite"

    def metadata(self):
        with closing(sqlite3.connect(self.output)) as connection:
            return read_index_metadata(connection)

    def prepare(self, **options):
        return build.build_acervo_index(self.database, self.output, cache_mib=16, batch_size=2, **options)

    @staticmethod
    def stop_after_first(event):
        if event["stage"] == "index_rows_committed":
            raise StopPreparation()

    def test_builds_all_visible_full_text_and_keeps_original_bytes_and_sidecars(self):
        before = self.fingerprint()
        events = []
        result = self.prepare(progress=events.append)
        self.assertEqual(result["state"], "ready")
        self.assertEqual((result["last_id"], result["scanned_rows"], result["indexed_rows"]), (6, 6, 6))
        committed = [event["last_id"] for event in events if event["stage"] == "index_rows_committed"]
        self.assertEqual(committed, [2, 4, 6])
        self.assertEqual(self.fingerprint(), before)
        self.assertFalse(any(Path(str(self.database) + suffix).exists() for suffix in ("-journal", "-wal", "-shm")))
        reader = AcervoSearchIndex(self.database, self.output)
        self.assertEqual([row["id"] for row in reader.search("FICTITIOUS")["records"]], [1, 2, 3])
        self.assertEqual(self.metadata()["state"], "ready")
        self.assertNotIn("PRIVATE", json.dumps(events))
        self.assertTrue(all("source_path" not in event and "source_identity" not in event for event in events))

    def test_full_text_beyond_preview_and_auxiliary_exclusions_are_preserved(self):
        self.query("UPDATE registros SET dados=? WHERE id=4", (json.dumps({"texto": "x" * 10000 + "FICTITIOUS_FAR_TOKEN"}),))
        self.query("UPDATE registros SET dados=? WHERE id=1", (json.dumps({"texto": "—" * 10000}),))
        self.query("UPDATE registros SET dados=? WHERE id=2", ('{"texto":""}',))
        result = self.prepare()
        self.assertEqual((result["scanned_rows"], result["indexed_rows"], result["hidden_rows"]), (6, 4, 2))
        reader = AcervoSearchIndex(self.database, self.output)
        far = reader.search("FICTITIOUS_FAR_TOKEN")
        self.assertEqual([row["id"] for row in far["records"]], [4])
        self.assertTrue(far["records"][0]["text_truncated"])
        self.assertEqual(reader.search("———")["records"], [])

    def test_interruption_after_commit_resumes_without_replaying_postings(self):
        with self.assertRaises(StopPreparation):
            self.prepare(progress=self.stop_after_first)
        self.assertEqual(self.metadata()["last_id"], 2)
        result = self.prepare()
        self.assertEqual((result["last_id"], result["indexed_rows"]), (6, 6))
        with closing(sqlite3.connect(self.output)) as connection:
            for table in ("fts_text", "fts_numeric"):
                connection.execute(f"INSERT INTO {table}({table}) VALUES('integrity-check')")
            connection.execute("CREATE VIRTUAL TABLE temp.words USING fts5vocab(main,fts_text,row)")
            self.assertEqual(connection.execute("SELECT doc FROM words WHERE term='fic'").fetchone()[0], 3)

    def test_transaction_failure_rolls_back_both_fts_tables_and_checkpoint(self):
        calls = 0
        original = build.numeric_terms

        def fail_second(text):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("FICTITIOUS_FAILURE")
            return original(text)

        with patch.object(build, "numeric_terms", side_effect=fail_second):
            with self.assertRaises(RuntimeError):
                self.prepare()
        self.assertEqual(self.metadata()["last_id"], 0)
        with closing(sqlite3.connect(self.output)) as connection:
            self.assertEqual(connection.execute("SELECT rowid FROM fts_text WHERE fts_text MATCH ?", ('"fic"',)).fetchall(), [])
        self.assertEqual(self.prepare()["indexed_rows"], 6)

    def test_completed_index_is_not_rebuilt_and_events_stay_bounded(self):
        first = self.prepare()
        events = []
        with patch.object(build.AcervoBrowser, "index_batch", side_effect=AssertionError("Original records reread")):
            second = self.prepare(progress=events.append)
        self.assertEqual(second, first)
        self.assertEqual(events[-1]["stage"], "index_already_complete")
        self.assertEqual(set(events[-1]), {"stage", *first})

    def test_partial_index_is_queryable_while_writer_continues_with_live_snapshot(self):
        snapshot = None
        observed = []

        def progress(event):
            nonlocal snapshot
            if event["stage"] == "index_rows_committed" and snapshot is None:
                snapshot = sqlite3.connect(self.output, isolation_level=None)
                snapshot.execute("BEGIN")
                observed.append(read_index_metadata(snapshot)["last_id"])
                result = AcervoSearchIndex(self.database, self.output).search("FICTITIOUS")
                observed.append(result["index"]["state"])
                observed.append([row["id"] for row in result["records"]])

        try:
            self.prepare(progress=progress)
            self.assertEqual(observed, [2, "building", [1, 2]])
            self.assertEqual(read_index_metadata(snapshot)["last_id"], 2)
        finally:
            if snapshot is not None:
                snapshot.close()
        self.assertEqual(self.metadata()["last_id"], 6)

    def test_changed_source_refuses_resume_without_reconfiguring_index(self):
        with self.assertRaises(StopPreparation):
            self.prepare(progress=self.stop_after_first)
        previous = hashlib.sha256(self.output.read_bytes()).digest()
        self.query("UPDATE registros SET dados='FICTITIOUS_CHANGED' WHERE id=1")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).digest(), previous)

    def test_invalid_checkpoint_is_not_treated_as_finished(self):
        self.prepare()
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("UPDATE meta SET value='7' WHERE key='last_id'")
            connection.commit()
        previous = hashlib.sha256(self.output.read_bytes()).digest()
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).digest(), previous)

    def test_unrelated_or_source_output_is_never_overwritten(self):
        before = self.fingerprint()
        with self.assertRaises(build.AcervoIndexBuildError):
            build.build_acervo_index(self.database, self.database)
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("CREATE TABLE unrelated(value)")
            connection.commit()
        other = hashlib.sha256(self.output.read_bytes()).digest()
        with self.assertRaises(build.AcervoIndexBuildError):
            self.prepare()
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).digest(), other)
        self.assertEqual(self.fingerprint(), before)

    def test_orphan_sidecars_are_preserved_without_creating_an_index(self):
        sidecar = Path(str(self.output) + "-wal")
        sidecar.write_bytes(b"FICTITIOUS_UNCLAIMED_SIDECAR")
        with self.assertRaises(build.AcervoIndexBuildError):
            self.prepare()
        self.assertFalse(self.output.exists())
        self.assertEqual(sidecar.read_bytes(), b"FICTITIOUS_UNCLAIMED_SIDECAR")

    def test_output_cannot_occupy_any_source_sqlite_filename_even_with_case_variants(self):
        before = self.fingerprint()
        original_files = set(self.root.iterdir())
        for suffix in ("", "-wal", "-shm", "-journal", "-WAL", "-SHM", "-JOURNAL"):
            destination = Path(str(self.database) + suffix)
            with self.subTest(suffix=suffix), self.assertRaises(build.AcervoIndexBuildError):
                build.build_acervo_index(self.database, destination)
            self.assertEqual(set(self.root.iterdir()), original_files)
            self.assertEqual(self.fingerprint(), before)

    def test_index_sidecars_and_lease_cannot_overlap_a_weirdly_named_source(self):
        original = self.database.read_bytes()
        for number, suffix in enumerate(("-wal", "-shm", "-journal", ".build.lock", "-WAL", ".BUILD.LOCK")):
            destination = self.root / ("fictitious-index-" + str(number))
            source = Path(str(destination) + suffix)
            source.write_bytes(original)
            original_files = set(self.root.iterdir())
            with self.subTest(suffix=suffix), self.assertRaises(build.AcervoIndexBuildError):
                build.build_acervo_index(source, destination)
            self.assertEqual(set(self.root.iterdir()), original_files)
            self.assertEqual(source.read_bytes(), original)
            self.assertFalse(destination.exists())

    def test_symbolic_output_and_lock_paths_are_rejected_without_touching_the_target(self):
        target = self.root / "fictitious-external.bin"
        target.write_bytes(b"FICTITIOUS_UNCHANGED_TARGET")
        try:
            self.output.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic links are not permitted by this Windows environment")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(target.read_bytes(), b"FICTITIOUS_UNCHANGED_TARGET")
        self.output.unlink()
        Path(str(self.output) + ".build.lock").symlink_to(target)
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.output.exists())
        self.assertEqual(target.read_bytes(), b"FICTITIOUS_UNCHANGED_TARGET")

    def test_source_change_between_read_and_commit_rolls_back_postings_and_checkpoint(self):
        original = build.numeric_terms
        changed = []

        def alter_source(text):
            if not changed:
                self.query("UPDATE registros SET dados='FICTITIOUS_CHANGED_DURING_BUILD' WHERE id=1")
                changed.append(True)
            return original(text)

        with patch.object(build, "numeric_terms", side_effect=alter_source), self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.metadata()["last_id"], 0)
        with closing(sqlite3.connect(self.output)) as connection:
            self.assertEqual(connection.execute("SELECT rowid FROM fts_text WHERE fts_text MATCH ?", ('"fic"',)).fetchall(), [])

    def test_numeric_overflow_keeps_records_searchable_and_zeroes_intact(self):
        value = "00012345678"
        self.query("UPDATE registros SET dados=? WHERE id=1", (json.dumps({"documento": value}),))
        with patch.object(build, "numeric_terms", return_value=None):
            self.prepare()
        with closing(sqlite3.connect(self.output)) as connection:
            self.assertEqual(connection.execute("SELECT id FROM numeric_overflow ORDER BY id").fetchall(), [(i,) for i in range(1, 7)])
        result = AcervoSearchIndex(self.database, self.output).search(value)
        self.assertEqual([row["id"] for row in result["records"]], [1])

    def test_real_source_corruption_records_explicit_gaps_and_preserves_every_file(self):
        page = self.query("SELECT rootpage FROM sqlite_schema WHERE name='registros'")[0][0]
        size = self.query("PRAGMA page_size")[0][0]
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
        before = self.fingerprint()
        result = self.prepare()
        self.assertEqual(result["state"], "partial")
        self.assertEqual((result["last_id"], result["scanned_rows"], result["indexed_rows"], result["gap_rows"]), (6, 0, 0, 6))
        self.assertEqual(result["gap_count"], 4)
        with closing(sqlite3.connect(self.output)) as connection:
            self.assertEqual(connection.execute("SELECT first_id,last_id FROM gaps ORDER BY first_id").fetchall(), [(1, 2), (3, 4), (5, 5), (6, 6)])
        self.assertEqual(self.fingerprint(), before)

    def test_empty_source_finishes_without_busy_loop(self):
        self.query("DELETE FROM registros")
        self.query("DELETE FROM lotes")
        self.query("UPDATE fontes SET linhas=0")
        result = self.prepare()
        self.assertEqual((result["state"], result["upper_id"], result["scanned_rows"]), ("ready", 0, 0))

    def test_invalid_configuration_is_rejected_before_creating_output(self):
        for options in ({"cache_mib": True}, {"cache_mib": 0}, {"batch_size": 0}, {"batch_size": 200001},
                        {"batch_mib": True}, {"batch_mib": 257}):
            with self.subTest(options=options), self.assertRaises(build.AcervoIndexBuildError):
                build.build_acervo_index(self.database, self.output, **options)
        self.assertFalse(self.output.exists())

    def test_second_writer_cannot_enter_a_live_preparation(self):
        checked = []

        def progress(event):
            if event["stage"] == "index_rows_committed" and not checked:
                with self.assertRaises(build.AcervoIndexBuildError):
                    self.prepare()
                checked.append(True)

        self.assertEqual(self.prepare(progress=progress)["indexed_rows"], 6)
        self.assertEqual(checked, [True])

    def test_abrupt_process_exit_releases_lease_and_resumes_confirmed_wal_batch(self):
        code = """
import os, sys
from leitor_dados.acervo_index_build import build_acervo_index
def progress(event):
    if event['stage'] == 'index_rows_committed':
        os._exit(73)
build_acervo_index(sys.argv[1],sys.argv[2],cache_mib=16,batch_size=2,progress=progress)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.database), str(self.output)],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr.decode(errors="replace"))
        self.assertEqual(self.metadata()["last_id"], 2)
        self.assertEqual(self.prepare()["indexed_rows"], 6)


if __name__ == "__main__":
    unittest.main()
