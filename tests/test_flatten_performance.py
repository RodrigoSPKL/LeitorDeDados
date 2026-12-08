"""Scaling and crash regressions for durable flat-folder move batches."""
from contextlib import closing
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from leitor_dados import flatten_archives as flat


class FlattenPerformanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name).resolve()
        self.root = self.parent / "Personas"
        self.root.mkdir()

    @staticmethod
    def add_plain_files(root, amount):
        directory = root / "nested" / "data"
        directory.mkdir(parents=True)
        expected = {}
        for number in range(amount):
            name = f"registro-{number:04d}.txt"
            content = f"fictitious source {number:04d}\n".encode("ascii")
            (directory / name).write_bytes(content)
            expected[name] = content
        return directory, expected

    @staticmethod
    def root_files(root):
        return {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}

    def organize(self, root=None, **kwargs):
        return flat.organize_folder(root or self.root, **kwargs)

    def journal_rows(self):
        with closing(sqlite3.connect(self.root / "backup/extrair-achatar/estado.sqlite")) as connection:
            return connection.execute("SELECT source,destination,done FROM moves ORDER BY rowid").fetchall()

    def assert_flat(self, root=None):
        root = root or self.root
        self.assertEqual([path.name for path in root.iterdir() if path.is_dir()], ["backup"])

    def test_many_files_use_bounded_root_scans_and_durable_transactions_per_batch(self):
        amount, batch_files = 193, 32
        source_directory, expected = self.add_plain_files(self.root, amount)
        statements, root_scans, synced, events = [], [], [], []
        original_connect = sqlite3.connect
        original_iterdir = Path.iterdir
        original_sync = flat._sync_directory

        def connect(*args, **kwargs):
            connection = original_connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        def iterdir(directory):
            if directory == self.root:
                root_scans.append(directory)
            return original_iterdir(directory)

        def sync(directory):
            synced.append(directory)
            return original_sync(directory)

        with patch.object(flat.sqlite3, "connect", side_effect=connect), patch.object(
                Path, "iterdir", iterdir), patch.object(flat, "_sync_directory", side_effect=sync):
            report = self.organize(batch_files=batch_files, progress=events.append)
        self.assertFalse(report["failures"], report)
        self.assertEqual(self.root_files(self.root), expected)
        self.assert_flat()
        batches = math.ceil(amount / batch_files)
        planned = [event for event in events if event["stage"] == "move_batch_planned" and event["kind"] == "publish"]
        committed = [event for event in events if event["stage"] == "move_batch_committed" and event["kind"] == "publish"]
        self.assertEqual(len(planned), batches)
        self.assertEqual(len(committed), batches)
        self.assertEqual(sum(event["files"] for event in committed), amount)
        self.assertTrue(all(1 <= event["files"] <= batch_files for event in planned))
        # Initialization/final bookkeeping may add a small fixed number of
        # scans or transactions. Neither may scale with individual files.
        self.assertLessEqual(len(root_scans), 12, root_scans)
        commits = sum(statement.strip().upper() == "COMMIT" for statement in statements)
        self.assertLessEqual(commits, 2 * batches + 10, commits)
        full_destination_scans = [statement for statement in statements
                                  if "SELECTDESTINATIONFROMMOVESWHEREKIND='PUBLISH'" in "".join(statement.upper().split())]
        self.assertLessEqual(len(full_destination_scans), 2, full_destination_scans)
        self.assertLessEqual(synced.count(self.root), batches + 2, synced)
        self.assertLessEqual(synced.count(source_directory), batches + 2, synced)

    def test_batch_size_does_not_change_colliding_file_names_or_contents(self):
        contents = io.BytesIO()
        expected_values = [b"existing root source\n"]
        with zipfile.ZipFile(contents, "w", compression=zipfile.ZIP_STORED) as archive:
            for number in range(75):
                payload = f"fictitious row {number:04d}\n".encode("ascii")
                expected_values.append(payload)
                archive.writestr(f"folder-{number:04d}/DADOS.csv", payload)
        roots = (self.root, self.parent / "OtherPersonas")
        for root in roots:
            root.mkdir(exist_ok=True)
            (root / "dados.csv").write_bytes(expected_values[0])
            source = root / "input.zip"
            source.write_bytes(contents.getvalue())
            os.utime(source, ns=(1700000000000000000, 1700000000000000000))
        for root, batch_files in zip(roots, (1, 32)):
            report = self.organize(root, batch_files=batch_files)
            self.assertFalse(report["failures"], report)
            self.assert_flat(root)
            files = self.root_files(root)
            self.assertCountEqual(files.values(), expected_values)
            self.assertEqual(len({name.casefold() for name in files}), len(files))
        self.assertEqual(self.root_files(roots[0]), self.root_files(roots[1]))

    def test_interruption_inside_a_move_batch_syncs_renames_and_resumes_once(self):
        source_directory, expected = self.add_plain_files(self.root, 9)
        publications, synced = [], []
        original_sync = flat._sync_directory

        def sync(directory):
            synced.append(directory)
            return original_sync(directory)

        def stop(event):
            if event["stage"] == "file_published":
                publications.append(event)
                if len(publications) == 3:
                    raise KeyboardInterrupt()

        with patch.object(flat, "_sync_directory", side_effect=sync), self.assertRaises(KeyboardInterrupt):
            self.organize(batch_files=9, progress=stop)
        self.assertEqual(len(self.root_files(self.root)), 3)
        self.assertEqual(len(list(source_directory.iterdir())), 6)
        self.assertIn(self.root, synced)
        self.assertIn(source_directory, synced)
        planned = self.journal_rows()
        self.assertEqual(len(planned), 9)
        self.assertEqual(len({row[1].casefold() for row in planned}), 9)
        report = self.organize(batch_files=4)
        self.assertFalse(report["failures"], report)
        self.assertEqual(self.root_files(self.root), expected)
        self.assertTrue(all(done == 1 for _, _, done in self.journal_rows()))
        self.assert_flat()
        first = self.root_files(self.root)
        self.organize(batch_files=128)
        self.assertEqual(self.root_files(self.root), first)

    def test_committed_plan_can_resume_when_interrupted_before_any_rename(self):
        _, expected = self.add_plain_files(self.root, 7)

        def stop(event):
            if event["stage"] == "move_batch_planned" and event["kind"] == "publish":
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.organize(batch_files=7, progress=stop)
        self.assertEqual(self.root_files(self.root), {})
        rows = self.journal_rows()
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(done == 0 for _, _, done in rows))
        destinations = {destination for _, destination, _ in rows}
        self.organize(batch_files=2)
        self.assertEqual(set(self.root_files(self.root)), destinations)
        self.assertEqual(self.root_files(self.root), expected)
        self.assert_flat()

    def test_abrupt_process_exit_recovers_a_partially_renamed_batch(self):
        _, expected = self.add_plain_files(self.root, 7)
        code = """
import os
import sys
from leitor_dados.flatten_archives import organize_folder
published = 0
def stop(event):
    global published
    if event['stage'] == 'file_published':
        published += 1
        if published == 3:
            os._exit(19)
organize_folder(sys.argv[1], batch_files=7, progress=stop)
"""
        response = subprocess.run([sys.executable, "-c", code, str(self.root)],
                                  cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(response.returncode, 19, response.stderr)
        self.assertEqual(len(self.root_files(self.root)), 3)
        rows = self.journal_rows()
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(done == 0 for _, _, done in rows))
        self.organize(batch_files=4)
        self.assertEqual(self.root_files(self.root), expected)
        self.assertTrue(all(done == 1 for _, _, done in self.journal_rows()))
        self.assert_flat()

    def test_replay_syncs_both_directories_after_last_rename_before_checkpoint(self):
        source_directory, expected = self.add_plain_files(self.root, 3)
        code = """
import os
import sys
from leitor_dados.flatten_archives import organize_folder
published = 0
def stop(event):
    global published
    if event['stage'] == 'file_published':
        published += 1
        if published == 3:
            os._exit(19)
organize_folder(sys.argv[1], batch_files=3, progress=stop)
"""
        response = subprocess.run([sys.executable, "-c", code, str(self.root)],
                                  cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(response.returncode, 19, response.stderr)
        self.assertEqual(self.root_files(self.root), expected)
        self.assertTrue(source_directory.is_dir())
        self.assertEqual(list(source_directory.iterdir()), [])
        self.assertTrue(all(done == 0 for _, _, done in self.journal_rows()))
        synced = []
        original_sync = flat._sync_directory

        def sync(directory):
            synced.append(directory)
            return original_sync(directory)

        with patch.object(flat, "_sync_directory", side_effect=sync):
            self.organize(batch_files=128)
        self.assertIn(self.root, synced)
        self.assertIn(source_directory, synced)
        self.assertEqual(self.root_files(self.root), expected)
        self.assertTrue(all(done == 1 for _, _, done in self.journal_rows()))
        self.assert_flat()

    def test_new_backup_directory_entries_are_synced_before_moves_are_committed(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("folder/data.txt", b"fictitious durable archive output\n")
        original = stream.getvalue()
        (self.root / "source.zip").write_bytes(original)
        backup = self.root / "backup"
        workspace = backup / "extrair-achatar"
        compactados = workspace / "compactados"
        sync_observations, committed = [], []
        original_sync = flat._sync_directory

        def sync(directory):
            children = frozenset(path.name for path in directory.iterdir()) if directory.is_dir() else frozenset()
            sync_observations.append((directory, children))
            return original_sync(directory)

        def progress(event):
            if event["stage"] == "file_published":
                self.assertTrue(any(path == self.root and "backup" in children for path, children in sync_observations))
                self.assertTrue(any(path == backup and "extrair-achatar" in children for path, children in sync_observations))
            if event["stage"] == "move_batch_committed" and event["kind"] == "backup":
                with closing(sqlite3.connect(workspace / "estado.sqlite")) as connection:
                    destination = connection.execute("SELECT destination FROM moves WHERE kind='backup' ORDER BY rowid DESC LIMIT 1").fetchone()[0]
                target = self.root / destination
                self.assertEqual(target.read_bytes(), original)
                # A sync of the parent before the new job directory was
                # created does not make that later directory entry durable.
                self.assertTrue(any(path == compactados and target.parent.name in children
                                    for path, children in sync_observations), sync_observations)
                committed.append(True)

        with patch.object(flat, "_sync_directory", side_effect=sync):
            report = self.organize(batch_files=16, progress=progress)
        self.assertFalse(report["failures"], report)
        self.assertEqual(committed, [True])
        self.assertEqual(self.root_files(self.root), {"data.txt": b"fictitious durable archive output\n"})
        self.assert_flat()

    def test_changed_archive_is_checked_before_replaying_unpublished_batch_files(self):
        old_output = {f"old-{number}.csv": f"old fictitious record {number}\n".encode("ascii") for number in range(7)}

        def zip_payload(files):
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
                for name, payload in files.items():
                    archive.writestr("nested/" + name, payload)
            return output.getvalue()

        source = self.root / "source.zip"
        source.write_bytes(zip_payload(old_output))

        def stop(event):
            if event["stage"] == "file_published":
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.organize(batch_files=7, progress=stop)
        before = {name: value for name, value in self.root_files(self.root).items() if name != "source.zip"}
        self.assertEqual(len(before), 1)
        self.assertEqual(len(self.journal_rows()), 7)
        replacement = zip_payload({"new.csv": b"new replacement archive must remain untouched\n"})
        source.write_bytes(replacement)
        report = self.organize(batch_files=128)
        self.assertTrue(report["failures"], report)
        self.assertEqual(source.read_bytes(), replacement)
        after = {name: value for name, value in self.root_files(self.root).items() if name != "source.zip"}
        self.assertEqual(after, before)
        self.assertNotIn("new.csv", after)
        remaining = {path.name: path.read_bytes() for path in (self.root / "backup/extrair-achatar/pendentes").rglob("*.csv")}
        self.assertCountEqual([*after.values(), *remaining.values()], old_output.values())

    def test_destination_created_after_reservation_is_not_overwritten(self):
        _, expected = self.add_plain_files(self.root, 4)
        external = []

        def insert_collision(event):
            if event["stage"] == "move_batch_planned" and event["kind"] == "publish" and not external:
                rows = self.journal_rows()
                target = self.root / rows[0][1]
                target.write_bytes(b"external file created after reservation\n")
                external.append(target)

        try:
            report = self.organize(batch_files=4, progress=insert_collision)
        except (ValueError, OSError):
            pass
        else:
            self.assertTrue(report["failures"], report)
        self.assertEqual(len(external), 1)
        self.assertEqual(external[0].read_bytes(), b"external file created after reservation\n")
        remaining = list((self.root / "nested/data").iterdir())
        self.assertCountEqual([path.read_bytes() for path in remaining], expected.values())
        external[0].unlink()  # Only the disposable file created by this test.
        self.organize(batch_files=128)
        self.assertEqual(self.root_files(self.root), expected)
        self.assert_flat()

    def test_legacy_one_file_checkpoint_resumes_with_larger_batches(self):
        _, expected = self.add_plain_files(self.root, 8)
        publications = []

        def stop(event):
            if event["stage"] == "file_published":
                publications.append(event)
                if len(publications) == 2:
                    raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.organize(batch_files=1, progress=stop)
        self.assertEqual(len(self.root_files(self.root)), 2)
        self.organize(batch_files=128)
        self.assertEqual(self.root_files(self.root), expected)
        self.assertEqual(len(self.journal_rows()), len(expected))
        self.assert_flat()

    def test_checkpoint_write_failure_leaves_reserved_files_recoverable(self):
        _, expected = self.add_plain_files(self.root, 5)
        original_connect = sqlite3.connect
        armed = []

        class FailedCheckpoint(sqlite3.Connection):
            def reject_checkpoint(self, sql):
                compact = " ".join(sql.upper().split())
                if armed and compact.startswith("UPDATE MOVES") and "DONE" in compact:
                    raise sqlite3.OperationalError("fictitious checkpoint write failure")

            def execute(self, sql, parameters=(), /):
                self.reject_checkpoint(sql)
                return super().execute(sql, parameters)

            def executemany(self, sql, parameters, /):
                self.reject_checkpoint(sql)
                return super().executemany(sql, parameters)

        def connect(*args, **kwargs):
            kwargs["factory"] = FailedCheckpoint
            return original_connect(*args, **kwargs)

        def arm(event):
            if event["stage"] == "move_batch_planned" and event["kind"] == "publish":
                armed.append(True)

        with patch.object(flat.sqlite3, "connect", side_effect=connect), self.assertRaises(sqlite3.Error):
            self.organize(batch_files=5, progress=arm)
        self.assertEqual(self.root_files(self.root), expected)
        rows = self.journal_rows()
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(done == 0 for _, _, done in rows))
        self.organize(batch_files=3)
        self.assertEqual(self.root_files(self.root), expected)
        self.assertTrue(all(done == 1 for _, _, done in self.journal_rows()))
        self.assert_flat()

    def test_cli_accepts_bounded_batch_option_and_returns_a_complete_report(self):
        _, expected = self.add_plain_files(self.root, 11)
        script = Path(__file__).resolve().parents[1] / "scripts/extrair_achatar.py"
        response = subprocess.run([sys.executable, str(script), "--folder", str(self.root), "--batch-files", "3"],
                                  cwd=self.parent, capture_output=True, text=True, encoding="utf-8",
                                  env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(response.returncode, 0, response.stderr)
        events = [json.loads(line) for line in response.stdout.splitlines()]
        self.assertEqual(events[-1]["stage"], "complete")
        self.assertFalse(any(event["stage"] in ("file_published", "volume_moved") for event in events))
        self.assertTrue(any(event["stage"] == "move_batch_committed" for event in events))
        self.assertEqual(self.root_files(self.root), expected)
        self.assert_flat()
        for invalid in (0, 4097, True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.organize(batch_files=invalid)


if __name__ == "__main__":
    unittest.main()
