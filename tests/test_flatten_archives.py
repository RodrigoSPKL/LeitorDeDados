"""Real nested archive and filesystem regressions for the flat-folder workflow."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from leitor_dados import flatten_archives as flat


def zip_bytes(members):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, value in members:
            archive.writestr(name, value)
    return output.getvalue()


def tar_bytes(members):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, value in members:
            info = tarfile.TarInfo(name)
            info.size = len(value)
            archive.addfile(info, io.BytesIO(value))
    return output.getvalue()


class FlattenArchivesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name).resolve()
        self.root = self.parent / "Personas"
        self.root.mkdir()

    def run_folder(self, **options):
        with redirect_stdout(io.StringIO()):
            return flat.organize_folder(self.root, **options)

    def files(self):
        return {path.name: path.read_bytes() for path in self.root.iterdir() if path.is_file()}

    def saved(self, name):
        return [path for path in (self.root / "backup").rglob(name) if path.is_file()]

    def assert_flat(self):
        self.assertEqual([path.name for path in self.root.iterdir() if path.is_dir()], ["backup"])
        self.assertFalse(any(path.is_symlink() for path in self.root.iterdir()))

    def assert_preserved(self, original):
        fingerprints = {hashlib.sha256(path.read_bytes()).digest() for path in self.root.rglob("*") if path.is_file()}
        self.assertIn(hashlib.sha256(original).digest(), fingerprints)

    def test_real_zip_inside_zip_inside_tar_is_extracted_and_originals_are_backed_up(self):
        csv = b"codigo|nome\n0001|PESSOA FICTICIA\n"
        third = tar_bytes([("inside/deep/registros.csv", csv)])
        second = zip_bytes([("another/deeper.tar", third), ("txt/notas.txt", b"texto ficticio\n")])
        original = zip_bytes([("level/inner.zip", second), ("docs/README.md", b"source note\n")])
        (self.root / "outer.zip").write_bytes(original)
        backup = self.root / "backup" / "previous"
        backup.mkdir(parents=True)
        old = backup / "never-extract.zip"
        old.write_bytes(zip_bytes([("must-not-appear.csv", b"private backup\n")]))
        old_bytes = old.read_bytes()

        report = self.run_folder()

        self.assertFalse(report.get("failures"), report)
        self.assert_flat()
        self.assertEqual(self.files(), {"registros.csv": csv, "notas.txt": b"texto ficticio\n", "README.md": b"source note\n"})
        self.assertEqual([path.read_bytes() for path in self.saved("outer.zip")], [original])
        self.assertEqual([path.read_bytes() for path in self.saved("inner.zip")], [second])
        self.assertEqual([path.read_bytes() for path in self.saved("deeper.tar")], [third])
        self.assertEqual(old.read_bytes(), old_bytes)

    def test_cli_operates_only_in_explicit_folder_and_emits_final_report(self):
        original = zip_bytes([("pasta com espaço/dados.csv", b"codigo\n0001\n")])
        (self.root / "arquivo [com espaço].zip").write_bytes(original)
        outside = self.parent / "outside.txt"
        outside.write_bytes(b"keep outside\n")
        script = Path(__file__).resolve().parents[1] / "scripts" / "extrair_achatar.py"
        response = subprocess.run([sys.executable, str(script), "--folder", str(self.root)],
                                  cwd=self.parent, capture_output=True, text=True, encoding="utf-8",
                                  env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(response.returncode, 0, response.stderr)
        final = json.loads(response.stdout.splitlines()[-1])
        self.assertEqual(final["stage"], "complete")
        self.assertEqual(final["status"], "complete")
        self.assertEqual(outside.read_bytes(), b"keep outside\n")
        self.assertEqual(self.files(), {"dados.csv": b"codigo\n0001\n"})
        self.assert_flat()
        self.assertEqual(json.loads((self.root / "backup/extrair-achatar/relatorio.json").read_text(encoding="utf-8"))["status"], "complete")

    def test_existing_files_nested_files_and_archive_collisions_preserve_every_content(self):
        (self.root / "dados.csv").write_bytes(b"already at root\n")
        for folder, content in (("one", b"first source\n"), ("two", b"second source\n")):
            nested = self.root / folder / "nested"
            nested.mkdir(parents=True)
            (nested / "dados.csv").write_bytes(content)
        (self.root / "more.zip").write_bytes(zip_bytes([("third/dados.csv", b"third source\n")]))
        self.run_folder()
        first = self.files()
        self.assert_flat()
        self.assertEqual(first["dados.csv"], b"already at root\n")
        self.assertCountEqual(first.values(), [b"already at root\n", b"first source\n", b"second source\n", b"third source\n"])
        self.assertEqual(len({name.casefold() for name in first}), 4)

        self.run_folder()
        self.assertEqual(self.files(), first)
        self.assertEqual(len(self.saved("more.zip")), 1)
        self.assert_flat()

    def test_two_distinct_source_files_with_equal_bytes_are_both_preserved(self):
        payload = b"same source bytes\n"
        (self.root / "record.txt").write_bytes(payload)
        nested = self.root / "deeper"
        nested.mkdir()
        (nested / "record.txt").write_bytes(payload)
        self.run_folder()
        self.assert_flat()
        self.assertEqual(len(self.files()), 2)
        self.assertEqual(list(self.files().values()), [payload, payload])

    def test_colliding_names_are_reserved_case_insensitively(self):
        (self.root / "Data.csv").write_bytes(b"root case\n")
        nested = self.root / "directory"
        nested.mkdir()
        (nested / "DATA.CSV").write_bytes(b"nested case\n")
        self.run_folder()
        self.assert_flat()
        self.assertEqual((self.root / "Data.csv").read_bytes(), b"root case\n")
        self.assertCountEqual(self.files().values(), [b"root case\n", b"nested case\n"])
        self.assertEqual(len({name.casefold() for name in self.files()}), 2)

    def test_interruption_after_atomic_publication_resumes_without_duplicate_files(self):
        payload = b"identifier|name\n0001|FICTITIOUS\n"
        original = zip_bytes([("folder/one.csv", payload), ("other/two.txt", b"second output\n")])
        (self.root / "input.zip").write_bytes(original)
        stopped = []

        def interrupt(event):
            if event["stage"] == "file_published":
                stopped.append(event)
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.run_folder(progress=interrupt)
        self.assertEqual(len(stopped), 1)
        self.assertEqual((self.root / "input.zip").read_bytes(), original)
        published = [value for name, value in self.files().items() if name != "input.zip"]
        self.assertEqual(len(published), 1)
        self.assertIn(published[0], (payload, b"second output\n"))

        report = self.run_folder()
        self.assertFalse(report.get("failures"), report)
        self.assert_flat()
        self.assertEqual(self.files(), {"one.csv": payload, "two.txt": b"second output\n"})
        self.assertEqual([path.read_bytes() for path in self.saved("input.zip")], [original])

    def test_nested_corruption_preserves_parent_archive_and_does_not_flatten_original_tree(self):
        payload = b"DAMAGE_THIS_NESTED_PAYLOAD"
        inner = bytearray(zip_bytes([("deep/unpublished.txt", payload)]))
        inner[inner.index(payload)] ^= 0x01
        original = zip_bytes([("sub/inner.zip", bytes(inner)), ("sub/sibling.txt", b"valid sibling\n")])
        (self.root / "outer.zip").write_bytes(original)
        existing = self.root / "keep-directory" / "keep.txt"
        existing.parent.mkdir()
        existing.write_bytes(b"existing file\n")
        report = self.run_folder()
        self.assertTrue(report.get("failures"), report)
        self.assertEqual((self.root / "outer.zip").read_bytes(), original)
        self.assertEqual(existing.read_bytes(), b"existing file\n")
        self.assertNotIn("unpublished.txt", self.files())

    def test_nested_depth_limit_preserves_top_archive(self):
        deep = zip_bytes([("data.txt", b"not yet published\n")])
        middle = zip_bytes([("deep.zip", deep)])
        original = zip_bytes([("middle.zip", middle)])
        (self.root / "outer.zip").write_bytes(original)
        report = self.run_folder(max_depth=1)
        self.assertTrue(report.get("failures"), report)
        self.assertEqual((self.root / "outer.zip").read_bytes(), original)
        self.assertNotIn("data.txt", self.files())

    def test_active_run_refuses_a_second_organizer_for_the_same_folder(self):
        (self.root / "input.zip").write_bytes(zip_bytes([("one.txt", b"one complete output\n")]))
        rejected = []

        def try_second_run(event):
            if event["stage"] == "archive_extracted" and not rejected:
                try:
                    self.run_folder()
                except (ValueError, OSError, RuntimeError) as error:
                    rejected.append(type(error).__name__)
                else:
                    self.fail("A simultaneous organizer was allowed to change the same folder")

        report = self.run_folder(progress=try_second_run)
        self.assertEqual(len(rejected), 1)
        self.assertFalse(report.get("failures"), report)
        self.assertEqual(self.files(), {"one.txt": b"one complete output\n"})
        self.assert_flat()

    def test_nested_directory_named_backup_is_data_and_reserved_leaf_name_is_renamed(self):
        nested = zip_bytes([("data/included.csv", b"nested directory is ordinary data\n")])
        original = zip_bytes([("folder/backup/inner.zip", nested),
                              ("other/backup", b"plain file with reserved basename\n")])
        (self.root / "outer.zip").write_bytes(original)
        report = self.run_folder()
        self.assertFalse(report.get("failures"), report)
        self.assert_flat()
        self.assertEqual(len(self.files()), 2)
        self.assertCountEqual(self.files().values(), [b"nested directory is ordinary data\n", b"plain file with reserved basename\n"])
        self.assertEqual([path.read_bytes() for path in self.saved("inner.zip")], [nested])

    def test_interrupted_multipart_backup_resumes_even_when_the_first_volume_has_moved(self):
        from leitor_dados.flat_archive_backend import ArchiveManifest, ArchiveMember
        originals = {"partes.part001.rar": b"first synthetic volume", "partes.part002.rar": b"second synthetic volume"}
        for name, content in originals.items():
            (self.root / name).write_bytes(content)
        extracted = []
        payload = b"identifier\n0001\n"

        def inspect(group, *, log_path=None):
            return ArchiveManifest(group, (ArchiveMember("data.csv", False, len(payload)),), len(payload), "test")

        def extract(manifest, destination, log):
            extracted.append(manifest.archive.name)
            (destination / "data.csv").write_bytes(payload)

        def interrupt(event):
            if event["stage"] == "volume_moved":
                raise KeyboardInterrupt()

        with patch.object(flat.backend, "inspect_set", side_effect=inspect), patch.object(flat.backend, "extract_set", side_effect=extract):
            with self.assertRaises(KeyboardInterrupt):
                self.run_folder(progress=interrupt)
            self.assertFalse((self.root / "partes.part001.rar").exists())
            self.assertTrue((self.root / "partes.part002.rar").exists())
            report = self.run_folder()

        self.assertFalse(report.get("failures"), report)
        self.assertEqual(extracted, ["partes.part001.rar"])
        self.assertEqual(self.files(), {"data.csv": payload})
        for name, content in originals.items():
            self.assertEqual([path.read_bytes() for path in self.saved(name)], [content])
        self.assert_flat()

    def test_changed_archive_after_extraction_cannot_publish_stale_staged_records(self):
        old = b"OLD_SYNTHETIC_RECORD"
        new = b"NEW_SYNTHETIC_RECORD"
        archive = self.root / "input.zip"
        archive.write_bytes(zip_bytes([("data.txt", old)]))
        previous = archive.stat()

        def interrupt(event):
            if event["stage"] == "archive_extracted":
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.run_folder(progress=interrupt)
        replacement = zip_bytes([("data.txt", new)])
        archive.write_bytes(replacement)
        os.utime(archive, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1000000000))
        self.run_folder()

        self.assertNotIn(old, self.files().values())
        self.assert_preserved(replacement)
        private_contents = [path.read_bytes() for path in (self.root / "backup").rglob("*") if path.is_file()]
        self.assertIn(old, private_contents)

    def test_existing_symlink_never_moves_or_copies_an_external_file(self):
        external = self.parent / "outside"
        external.mkdir()
        marker = external / "must-stay.txt"
        marker.write_bytes(b"outside the authorized folder\n")
        link = self.root / "link-outside"
        try:
            link.symlink_to(external, target_is_directory=True)
        except OSError:
            self.skipTest("Creating symbolic links is unavailable in this Windows environment")
        try:
            self.run_folder()
        except (ValueError, OSError):
            pass
        self.assertEqual(marker.read_bytes(), b"outside the authorized folder\n")
        self.assertNotIn("must-stay.txt", self.files())

    def test_empty_directories_are_removed_after_files_are_moved(self):
        (self.root / "empty" / "also-empty").mkdir(parents=True)
        (self.root / "normal" / "nested").mkdir(parents=True)
        (self.root / "normal" / "nested" / "plain.txt").write_bytes(b"keep\n")
        self.run_folder()
        self.assert_flat()
        self.assertEqual(self.files(), {"plain.txt": b"keep\n"})

    def test_zip_path_traversal_preserves_original_and_never_writes_outside_root(self):
        original = zip_bytes([("../escaped.csv", b"do not publish\n")])
        (self.root / "unsafe.zip").write_bytes(original)
        report = self.run_folder()
        self.assertTrue(report.get("failures"), report)
        self.assertFalse((self.parent / "escaped.csv").exists())
        self.assert_preserved(original)
        self.assertNotIn("escaped.csv", self.files())

    def test_zip_unix_symlink_is_rejected_before_following_it(self):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            entry = zipfile.ZipInfo("link")
            entry.create_system = 3
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(entry, "../outside")
        original = output.getvalue()
        (self.root / "link.zip").write_bytes(original)
        report = self.run_folder()
        self.assertTrue(report.get("failures"), report)
        self.assert_preserved(original)
        self.assertFalse((self.root / "link").is_symlink())

    def test_tar_symlink_and_special_file_are_rejected(self):
        for kind in (tarfile.SYMTYPE, tarfile.FIFOTYPE):
            with self.subTest(kind=kind):
                output = io.BytesIO()
                with tarfile.open(fileobj=output, mode="w") as archive:
                    member = tarfile.TarInfo("special")
                    member.type = kind
                    member.linkname = "../outside"
                    archive.addfile(member)
                original = output.getvalue()
                path = self.root / ("special-" + kind.decode("ascii") + ".tar")
                path.write_bytes(original)
                report = self.run_folder()
                self.assertTrue(report.get("failures"), report)
                self.assert_preserved(original)
                self.assertFalse((self.root / "special").exists())

    def test_crc_failure_never_publishes_partial_extraction_or_loses_archive(self):
        payload = b"UNIQUE_CORRUPT_ME_PAYLOAD"
        damaged = bytearray(zip_bytes([("dir/payload.txt", payload)]))
        offset = damaged.index(payload)
        damaged[offset] ^= 0x01
        original = bytes(damaged)
        (self.root / "damaged.zip").write_bytes(original)
        (self.root / "keep.txt").write_bytes(b"existing source\n")
        report = self.run_folder()
        self.assertTrue(report.get("failures"), report)
        self.assert_preserved(original)
        self.assertEqual((self.root / "keep.txt").read_bytes(), b"existing source\n")
        self.assertNotIn("payload.txt", self.files())

    def test_orphan_multipart_archives_are_reported_and_never_treated_as_plain_data(self):
        originals = {"missing.part002.rar": b"RAR orphan placeholder", "missing.7z.002": b"7z orphan placeholder"}
        for name, content in originals.items():
            (self.root / name).write_bytes(content)
        report = self.run_folder()
        self.assertTrue(report.get("failures"), report)
        for content in originals.values():
            self.assert_preserved(content)


if __name__ == "__main__":
    unittest.main()
