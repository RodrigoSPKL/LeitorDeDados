"""RAR directory suffix compatibility preserves every file without name merging."""
from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from leitor_dados import flat_archive_backend as backend
from leitor_dados import flatten_archives as flat


class RarFlatCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.archive = self.root / "fictional.rar"
        self.archive.write_bytes(b"FICTIONAL RAR PLACEHOLDER")
        self.item = backend.ArchiveSet(self.archive, "rar", (self.archive,))

    @contextmanager
    def listing(self, entries):
        document = {"lsarFormatName": "RAR 5", "lsarProperties": {"XADVolumes": [str(self.archive)]},
                    "lsarContents": entries}
        with patch.object(backend.shutil, "which", side_effect=lambda name: name), patch.object(
                backend, "_run_listing", return_value=json.dumps(document, ensure_ascii=True).encode("ascii")):
            yield

    def entry(self, name, size=4, *, directory=False, **properties):
        return {"XADFileName": name, "XADFileSize": size, "XADIsDirectory": directory, **properties}

    def inspect(self, entries):
        with self.listing(entries):
            return backend.inspect_set(self.item)

    def test_internal_directory_suffixes_use_flat_manifest_with_safe_unchanged_leaf_names(self):
        manifest = self.inspect([
            self.entry("folder ", directory=True),
            self.entry("folder /subfolder./dados.xlsx", 12),
            self.entry("folder /empty. ", directory=True),
            self.entry("folder /caf\u00e9.txt", 4),
        ])

        self.assertEqual(manifest.backend, "unrar-flat")
        self.assertEqual(manifest.members, (backend.ArchiveMember("dados.xlsx", False, 12),
                                           backend.ArchiveMember("caf\u00e9.txt", False, 4)))
        self.assertEqual(manifest.expanded_bytes, 16)
        self.assertEqual(manifest.volumes, (self.archive,))
        self.assertEqual(self.archive.read_bytes(), b"FICTIONAL RAR PLACEHOLDER")

    def test_regular_rar_keeps_normal_backend_and_full_paths(self):
        manifest = self.inspect([self.entry("folder", directory=True), self.entry("folder/dados.txt")])

        self.assertEqual(manifest.backend, "unrar")
        self.assertEqual([member.name for member in manifest.members], ["folder", "folder/dados.txt"])

    def test_directory_only_compatibility_refuses_ambiguous_archive_without_files(self):
        with self.assertRaises(backend.ArchiveBackendError) as caught:
            self.inspect([self.entry("empty ", directory=True)])
        self.assertEqual(caught.exception.details["reason"], "no_regular_files")
        self.assertEqual(list(self.root.iterdir()), [self.archive])

    def test_regular_directory_only_rar_keeps_its_normal_manifest(self):
        manifest = self.inspect([self.entry("empty", directory=True)])
        self.assertEqual(manifest.backend, "unrar")
        self.assertEqual(manifest.members, (backend.ArchiveMember("empty", True, 0),))

    def test_safe_flat_manifest_still_refuses_equal_casefold_or_unicode_equivalent_leaves(self):
        for names in (("folder /same.txt", "other/same.txt"),
                      ("folder /SAME.txt", "other/same.txt"),
                      ("folder /caf\u00e9.txt", "other/cafe\u0301.txt")):
            with self.subTest(names=names), self.assertRaises(backend.ArchiveBackendError):
                self.inspect([self.entry(name) for name in names])

    def test_trailing_file_suffixes_are_not_renamed_or_ignored(self):
        for name in ("folder /dados.txt ", "folder /dados.txt.", "dados.txt ", "dados.txt."):
            with self.subTest(name=name), self.assertRaises(backend.ArchiveBackendError):
                self.inspect([self.entry(name)])
        self.assertEqual(list(self.root.iterdir()), [self.archive])

    def test_directory_compatibility_does_not_allow_traversal_drives_controls_or_reserved_names(self):
        for name in ("folder /../outside.txt", "/folder /outside.txt", "C:/folder /outside.txt",
                     "folder /part:stream/outside.txt", "folder /NUL/outside.txt", "folder /CON.txt",
                     "folder /line\nbreak/outside.txt", "folder /.. /outside.txt", "folder /.../outside.txt",
                     "folder / /outside.txt"):
            with self.subTest(name=name), self.assertRaises(backend.ArchiveBackendError):
                self.inspect([self.entry(name)])
        self.assertEqual(list(self.root.iterdir()), [self.archive])

    def test_original_member_duplicates_case_collisions_and_ancestor_conflicts_are_checked_before_flatten(self):
        cases = [
            [self.entry("folder /same.txt"), self.entry("folder /same.txt")],
            [self.entry("folder /one.txt"), self.entry("FOLDER /two.txt")],
            [self.entry("folder /one.txt"), self.entry("folder /one.txt/two.txt")],
        ]
        for entries in cases:
            with self.subTest(entries=entries), self.assertRaises(backend.ArchiveBackendError):
                self.inspect(entries)

    def test_directory_compatibility_preserves_rar_link_encryption_and_special_type_rejections(self):
        for properties in ({"XADIsLink": True}, {"XADIsEncrypted": True},
                           {"XADIsFIFO": True}, {"XADPosixPermissions": 0o020600}):
            with self.subTest(properties=properties), self.assertRaises(backend.ArchiveBackendError):
                self.inspect([self.entry("folder /data.txt", **properties)])

    def test_flat_rar_uses_one_native_e_call_and_verifies_file_bytes_without_creating_archive_directories(self):
        manifest = self.inspect([self.entry("folder /data.txt"), self.entry("empty ", directory=True)])
        destination = self.root / "staging"

        def native(command, **options):
            self.assertEqual(command[:5], ["unrar", "e", "-cfg-", "-o-", "-p-"])
            self.assertEqual(command[-2:], [str(self.archive), str(destination) + os.sep])
            self.assertNotIn("RAR", options["env"])
            self.assertEqual(list(destination.iterdir()), [])
            (destination / "data.txt").write_bytes(b"DATA")
            options["stdout"].write(b"All OK\n")
            return SimpleNamespace(returncode=0)

        with patch.dict(os.environ, {"RAR": "-o+ -df"}), patch.object(
                backend.subprocess, "run", side_effect=native) as run:
            backend.extract_set(manifest, destination, self.root / "private.log")

        self.assertEqual(run.call_count, 1)
        self.assertEqual([path.name for path in destination.iterdir()], ["data.txt"])
        self.assertEqual((destination / "data.txt").read_bytes(), b"DATA")
        self.assertEqual(self.archive.read_bytes(), b"FICTIONAL RAR PLACEHOLDER")

    def test_flat_rar_success_message_cannot_publish_missing_extra_or_wrong_sized_output(self):
        manifest = self.inspect([self.entry("folder /data.txt")])
        for index, contents in enumerate(({}, {"data.txt": b"bad"}, {"data.txt": b"DATA", "extra": b"EXTRA"})):
            destination = self.root / f"staging-{index}"

            def native(command, **options):
                for name, payload in contents.items():
                    (destination / name).write_bytes(payload)
                options["stdout"].write(b"All OK\n")
                return SimpleNamespace(returncode=0)

            with self.subTest(contents=contents), patch.object(backend.subprocess, "run", side_effect=native):
                with self.assertRaises(backend.ArchiveBackendError):
                    backend.extract_set(manifest, destination, self.root / f"bad-{index}.log")
        self.assertTrue(self.archive.exists())

    def test_flat_rar_refuses_occupied_stage_before_native_extractor(self):
        manifest = self.inspect([self.entry("folder /data.txt")])
        destination = self.root / "staging"
        destination.mkdir()
        (destination / "keep.txt").write_bytes(b"KEEP")
        with patch.object(backend.subprocess, "run") as run, self.assertRaises(backend.ArchiveBackendError):
            backend.extract_set(manifest, destination, self.root / "private.log")
        run.assert_not_called()
        self.assertEqual((destination / "keep.txt").read_bytes(), b"KEEP")

    def test_flat_rar_pipeline_recurses_nested_archive_then_backs_up_originals_and_is_idempotent(self):
        nested = BytesIO()
        with zipfile.ZipFile(nested, "w") as source:
            source.writestr("csv/data.csv", b"code\nFICTIONAL\n")
        payloads = {"nested.zip": nested.getvalue(), "dados.xlsx": b"FICTIONAL WORKBOOK CONTAINER"}
        entries = [self.entry("folder /" + name, len(payload)) for name, payload in payloads.items()]

        def native(command, **options):
            destination = Path(command[-1])
            for name, payload in payloads.items():
                (destination / name).write_bytes(payload)
            return SimpleNamespace(returncode=0)

        with self.listing(entries), patch.object(backend.subprocess, "run", side_effect=native) as run:
            report = flat.organize_folder(self.root)
            again = flat.organize_folder(self.root)

        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(again["status"], "complete", again)
        self.assertEqual(run.call_count, 1)
        self.assertEqual({path.name for path in self.root.iterdir()}, {"backup", "data.csv", "dados.xlsx"})
        self.assertEqual((self.root / "data.csv").read_bytes(), b"code\nFICTIONAL\n")
        self.assertEqual((self.root / "dados.xlsx").read_bytes(), payloads["dados.xlsx"])
        stored = self.root / "backup" / "extrair-achatar" / "compactados"
        self.assertEqual([path.read_bytes() for path in stored.rglob("fictional.rar")], [b"FICTIONAL RAR PLACEHOLDER"])
        self.assertEqual([path.read_bytes() for path in stored.rglob("nested.zip")], [payloads["nested.zip"]])

    def test_flat_rar_native_failure_preserves_original_and_does_not_publish_partial(self):
        entries = [self.entry("folder /data.txt")]

        def native(command, **options):
            (Path(command[-1]) / "data.txt").write_bytes(b"PARTIAL")
            return SimpleNamespace(returncode=3)

        with self.listing(entries), patch.object(backend.subprocess, "run", side_effect=native):
            report = flat.organize_folder(self.root)

        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["failures"][0]["details"]["tool_exit_code"], 3)
        self.assertTrue(self.archive.is_file())
        self.assertFalse((self.root / "data.txt").exists())
        pending = self.root / "backup" / "extrair-achatar" / "pendentes"
        self.assertEqual([path.read_bytes() for path in pending.rglob("data.txt")], [b"PARTIAL"])


if __name__ == "__main__":
    unittest.main()
