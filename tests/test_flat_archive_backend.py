from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from leitor_dados import flat_archive_backend as backend


class FlatArchiveBackendTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def file(self, name, contents=b"archive fixture"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def seven_listing(self, entries, *, volumes=None):
        header = "7-Zip fixture\n\n--\nPath = archive.7z.001\nType = Split\n"
        if volumes is not None:
            header += f"Volumes = {volumes}\n"
        header += "--\nPath = archive.7z\nType = 7z\nPhysical Size = 30\n\n----------\n"
        return (header + "\n\n".join("\n".join(f"{key} = {value}" for key, value in entry.items())
                                          for entry in entries) + "\n").encode()

    @contextmanager
    def seven(self, entries, *, volumes=None):
        with patch.object(backend.shutil, "which", side_effect=lambda name: "7zz" if name == "7zz" else None), patch.object(
                backend, "_run_listing", return_value=self.seven_listing(entries, volumes=volumes)) as listing:
            yield listing

    def test_discovery_groups_standard_volumes_once_and_flags_orphans_without_tools(self):
        names = ["a.part001.rar", "a.part002.rar", "b.rar", "b.r00", "b.r01",
                 "c.7z.001", "c.7z.002", "d.zip.001", "d.zip.002", "e.z01", "e.z02", "e.zip",
                 "named.7z-003.001", "named.7z-003.002", "named.7z-003.003",
                 "orphan.part002.rar", "orphan.7z.002", "gap.7z.001", "gap.7z.003",
                 "huge.part999999999999999999999.rar"]
        for name in names:
            self.file(name)
        groups = backend.discover_sets(self.root)
        self.assertEqual(len(groups), 10)
        self.assertEqual(sum(bool(group.error) for group in groups), 4)
        self.assertEqual(sum(len(group.volumes) for group in groups), len(names))
        self.assertEqual(next(group for group in groups if group.archive.name == "e.zip").volumes[-1].name, "e.zip")
        with patch.object(backend.shutil, "which", side_effect=AssertionError("Orphan must fail before tools")):
            for group in groups:
                if group.error:
                    with self.assertRaises(backend.ArchiveBackendError):
                        backend.inspect_set(group)

    def test_only_explicit_backup_exclusions_apply_including_nested_backup_members(self):
        protected = self.file("backup/outer.zip")
        nested = self.file("source/backup/inner.zip")
        found = backend.discover_sets(self.root, exclude_paths=(self.root / "backup",))
        self.assertEqual([group.archive for group in found], [nested])
        self.assertIn(protected, [group.archive for group in backend.discover_sets(self.root)])

    def test_zip_based_documents_and_packages_remain_final_files_but_misnamed_archives_are_recognized(self):
        for extension in ("xlsx", "xlsm", "docx", "pptx", "ods", "epub", "jar", "apk"):
            path = self.root / ("document." + extension)
            with zipfile.ZipFile(path, "w") as source:
                source.writestr("document.xml", b"<document/>")
            self.assertFalse(backend.recognized_archive(path))
        hidden = self.root / "misnamed.csv"
        with zipfile.ZipFile(hidden, "w") as source:
            source.writestr("data.txt", b"DATA")
        self.assertTrue(backend.recognized_archive(hidden))
        self.assertEqual([item.archive for item in backend.discover_sets(self.root)], [hidden])

    def test_zip_and_tar_really_extract_declared_bytes_including_empty_directories(self):
        archive = self.root / "sample.zip"
        with zipfile.ZipFile(archive, "w") as source:
            source.writestr("./", b"")
            source.writestr("empty/nested/", b"")
            source.writestr("folder/data.csv", b"code\nTEST\n")
        tar = self.root / "sample.tar"
        with tarfile.open(tar, "w") as source:
            info = tarfile.TarInfo("folder/another.txt")
            info.size = 3
            source.addfile(info, BytesIO(b"XYZ"))
        before = {path: path.read_bytes() for path in (archive, tar)}
        for index, group in enumerate(backend.discover_sets(self.root)):
            manifest = backend.inspect_set(group)
            destination = self.root / f"output-{index}"
            backend.extract_set(manifest, destination, self.root / f"output-{index}.log")
            self.assertEqual(sum(path.stat().st_size for path in destination.rglob("*") if path.is_file()), manifest.expanded_bytes)
        self.assertTrue(all(path.read_bytes() == value for path, value in before.items()))

    def test_zip_paths_links_and_case_or_ancestor_collisions_fail_before_output(self):
        bad = [("../escape.txt", "ordinary"), ("/absolute", "ordinary"),
               ("C:/outside", "ordinary"), ("link", "symlink"), ("NUL", "ordinary")]
        for index, (name, mode) in enumerate(bad):
            archive = self.root / f"bad-{index}.zip"
            with zipfile.ZipFile(archive, "w") as source:
                if mode == "symlink":
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    source.writestr(info, "../outside")
                else:
                    source.writestr(name, "payload")
            with self.subTest(name=name), self.assertRaises(backend.ArchiveBackendError):
                backend.inspect_set(backend.ArchiveSet(archive, "zip", (archive,)))
        for names in (("same.csv", "SAME.csv"), ("node", "node/child.csv")):
            archive = self.root / "collision.zip"
            with zipfile.ZipFile(archive, "w") as source:
                for name in names:
                    source.writestr(name, "payload")
            with self.assertRaises(backend.ArchiveBackendError):
                backend.inspect_set(backend.ArchiveSet(archive, "zip", (archive,)))

    def test_7zip_slt_parses_split_headers_members_and_all_volumes(self):
        first, second = self.file("archive.7z.001"), self.file("archive.7z.002")
        entries = [{"Path": "folder", "Folder": "+", "Size": "0"},
                   {"Path": "folder/data.csv", "Size": "4", "Attributes": "A_ -rw-r--r--", "Encrypted": "-"}]
        with self.seven(entries, volumes=2) as listing:
            manifest = backend.inspect_set(backend.discover_sets(self.root)[0])
        self.assertEqual(manifest.archive, first)
        self.assertEqual(manifest.volumes, (first, second))
        self.assertEqual(manifest.expanded_bytes, 4)
        self.assertEqual([member.name for member in manifest.members], ["folder", "folder/data.csv"])
        command = listing.call_args.args[0]
        self.assertIn("-slt", command)
        self.assertIn("-sccUTF-8", command)
        self.assertEqual(command[-2:], ["--", str(first)])
        with self.seven(entries, volumes=3), self.assertRaises(backend.ArchiveBackendError):
            backend.inspect_set(backend.discover_sets(self.root)[0])

    def test_7zip_lists_reject_links_passwords_and_special_or_unsafe_paths(self):
        archive = self.file("archive.7z")
        item = backend.ArchiveSet(archive, "7z", (archive,))
        bad_entries = [
            [{"Path": "../escape", "Size": "1"}],
            [{"Path": "normal", "Size": "1", "Symbolic Link": "../outside"}],
            [{"Path": "normal", "Size": "1", "Hard Link": "target"}],
            [{"Path": "normal", "Size": "1", "Attributes": "A_ prw-------"}],
            [{"Path": "normal", "Size": "1", "Encrypted": "+"}],
            [{"Path": "normal", "Size": "1", "Anti": "+"}],
            [{"Path": "same", "Size": "1"}, {"Path": "same/file", "Size": "1"}],
        ]
        for entries in bad_entries:
            with self.subTest(entries=entries), self.seven(entries), self.assertRaises(backend.ArchiveBackendError):
                backend.inspect_set(item)

    def test_external_7zip_extract_args_use_only_empty_stage_and_verify_actual_files(self):
        archive = self.file("archive.7z")
        with self.seven([{"Path": "folder/data.txt", "Size": "4", "Encrypted": "-"}]):
            manifest = backend.inspect_set(backend.ArchiveSet(archive, "7z", (archive,)))
        output = self.root / "output"
        log = self.root / "extract.log"
        def run(command, **kwargs):
            self.assertEqual(command[0:2], ["7zz", "x"])
            self.assertIn("-o" + str(output), command)
            self.assertIn("-p-", command)
            self.assertIn("-spd", command)
            self.assertEqual(command[-2:], ["--", str(archive)])
            (output / "folder").mkdir()
            (output / "folder/data.txt").write_bytes(b"DATA")
            kwargs["stdout"].write(b"Everything is Ok\n")
            return SimpleNamespace(returncode=0)
        before = archive.read_bytes()
        with patch.object(backend.subprocess, "run", side_effect=run):
            backend.extract_set(manifest, output, log)
        self.assertEqual((output / "folder/data.txt").read_bytes(), b"DATA")
        self.assertEqual(archive.read_bytes(), before)
        with patch.object(backend.subprocess, "run", side_effect=AssertionError("Must refuse nonempty stage")), self.assertRaises(backend.ArchiveBackendError):
            backend.extract_set(manifest, output, log)

    def test_external_all_ok_is_insufficient_for_missing_extra_or_wrong_size(self):
        archive = self.file("archive.7z")
        manifest = backend.ArchiveManifest(backend.ArchiveSet(archive, "7z", (archive,)),
                                           (backend.ArchiveMember("data.csv", False, 4),), 4, "7zip", "7zz")
        for index, files in enumerate(({}, {"data.csv": b"bad"}, {"data.csv": b"DATA", "extra.csv": b"x"})):
            output = self.root / f"bad-output-{index}"
            def run(command, **kwargs):
                for name, contents in files.items():
                    (output / name).write_bytes(contents)
                return SimpleNamespace(returncode=0)
            with patch.object(backend.subprocess, "run", side_effect=run), self.assertRaises(backend.ArchiveBackendError):
                backend.extract_set(manifest, output, self.root / f"bad-{index}.log")
            self.assertTrue(archive.exists())

    def test_rar_json_volumes_and_unrar_arguments_are_verified(self):
        first, second = self.file("a.part001.rar"), self.file("a.part002.rar")
        item = backend.discover_sets(self.root)[0]
        listing = {"lsarFormatName": "RAR 5", "lsarProperties": {"XADVolumes": [str(first), str(second)]},
                   "lsarContents": [{"XADFileName": "folder/data.txt", "XADFileSize": 4}]}
        with patch.object(backend.shutil, "which", side_effect=lambda name: name), patch.object(
                backend, "_run_listing", return_value=json.dumps(listing).encode()):
            manifest = backend.inspect_set(item)
        output = self.root / "rar-output"
        def run(command, **kwargs):
            self.assertEqual(command[:5], ["unrar", "x", "-cfg-", "-o-", "-p-"])
            self.assertEqual(command[-2:], [str(first), str(output) + os.sep])
            self.assertNotIn("RAR", kwargs["env"])
            (output / "folder").mkdir()
            (output / "folder/data.txt").write_bytes(b"DATA")
            return SimpleNamespace(returncode=0)
        with patch.dict(os.environ, {"RAR": "untrusted switches"}), patch.object(backend.subprocess, "run", side_effect=run):
            backend.extract_set(manifest, output, self.root / "rar.log")
        listing["lsarProperties"]["XADVolumes"] = [str(first)]
        with patch.object(backend.shutil, "which", return_value="tool"), patch.object(
                backend, "_run_listing", return_value=json.dumps(listing).encode()), self.assertRaises(backend.ArchiveBackendError):
            backend.inspect_set(item)

    def test_logs_cannot_append_to_any_original_volume(self):
        archive = self.root / "data.zip"
        with zipfile.ZipFile(archive, "w") as source:
            source.writestr("file.txt", "DATA")
        manifest = backend.inspect_set(backend.discover_sets(self.root)[0])
        before = archive.read_bytes()
        with self.assertRaises(backend.ArchiveBackendError):
            backend.extract_set(manifest, self.root / "output", archive)
        self.assertEqual(archive.read_bytes(), before)

    def test_discovery_classifies_each_filename_once_and_probes_plain_files_once(self):
        for index in range(60):
            self.file(f"rar-{index:03d}.rar")
            self.file(f"rar-{index:03d}.r00")
            self.file(f"rar-{index:03d}.r01")
            self.file(f"zip-{index:03d}.zip")
            self.file(f"zip-{index:03d}.z01")
        for index in range(20):
            self.file(f"plain-{index:03d}.csv", b"ordinary data")
            self.file(f"document-{index:03d}.xlsx", b"final container")
        filenames = 60 * 5 + 20 * 2
        with patch.object(backend, "_family", wraps=backend._family) as classify, patch.object(
                backend, "_magic_kind", wraps=backend._magic_kind) as probe:
            groups = backend.discover_sets(self.root)
        self.assertEqual(len(groups), 120)
        self.assertTrue(all(group.error is None for group in groups))
        self.assertEqual(sum(len(group.volumes) for group in groups), 300)
        self.assertEqual(classify.call_count, filenames)
        self.assertEqual(probe.call_count, 20)

    def test_discovery_uses_direntry_stat_without_restat_of_named_archive_paths(self):
        for name in ("old.rar", "old.r00", "old.r01", "multi.7z.001", "multi.7z.002"):
            self.file(name)
        with patch.object(Path, "lstat", side_effect=AssertionError("Discovery must reuse directory metadata")):
            groups = backend.discover_sets(self.root)
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(group.error is None for group in groups))
        # Extraction still refreshes source signatures; DirEntry's cached link
        # count is deliberately not used as an authorization to read an archive.
        with patch.object(backend, "_signature", side_effect=backend.ArchiveBackendError("fresh identity refused")):
            with self.assertRaisesRegex(backend.ArchiveBackendError, "fresh identity"):
                backend.inspect_set(groups[0])

    def test_native_output_file_is_synced_before_extract_returns_and_sync_errors_preserve_sources(self):
        archive = self.file("sync.7z")
        manifest = backend.ArchiveManifest(backend.ArchiveSet(archive, "7z", (archive,)),
                                           (backend.ArchiveMember("folder/data.txt", False, 4),), 4, "7zip", "7zz")
        before = archive.read_bytes()
        original_fsync, synced = backend.os.fsync, []

        def observe_sync(descriptor):
            info = os.fstat(descriptor)
            synced.append((stat.S_ISREG(info.st_mode), info.st_size))
            return original_fsync(descriptor)

        def extract(command, **kwargs):
            output = Path(next(value[2:] for value in command if value.startswith("-o") and value != "-aoa"))
            (output / "folder").mkdir()
            (output / "folder/data.txt").write_bytes(b"DATA")
            return SimpleNamespace(returncode=0)

        with patch.object(backend.subprocess, "run", side_effect=extract), patch.object(backend.os, "fsync", side_effect=observe_sync):
            backend.extract_set(manifest, self.root / "synced", self.root / "synced.log")
        self.assertIn((True, 4), synced)
        with patch.object(backend.subprocess, "run", side_effect=extract), patch.object(
                backend, "_sync_extracted_file", side_effect=OSError("simulated sync failure")):
            with self.assertRaises(backend.ArchiveBackendError):
                backend.extract_set(manifest, self.root / "not-synced", self.root / "not-synced.log")
        self.assertEqual(archive.read_bytes(), before)
        self.assertEqual((self.root / "not-synced/folder/data.txt").read_bytes(), b"DATA")

    def test_stdlib_copy_does_not_repeat_native_file_sync(self):
        archive = self.root / "normal.zip"
        with zipfile.ZipFile(archive, "w") as source:
            source.writestr("folder/data.txt", b"DATA")
        manifest = backend.inspect_set(backend.discover_sets(self.root)[0])
        with patch.object(backend, "_sync_extracted_file", side_effect=AssertionError("_copy already synced the payload")):
            backend.extract_set(manifest, self.root / "normal-output", self.root / "normal.log")
        self.assertEqual((self.root / "normal-output/folder/data.txt").read_bytes(), b"DATA")


if __name__ == "__main__":
    unittest.main()
