"""A misleading suffix must not select the wrong standalone archive reader."""
from io import BytesIO
import gzip
from pathlib import Path
import struct
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from leitor_dados import flat_archive_backend as backend


class ArchiveSignatureDispatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def zip(self, name, *, member="folder/example.csv", content=b"code|name\n001|FICTIONAL\n"):
        archive = self.root / name
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as source:
            source.writestr(member, content)
        return archive

    def tar(self, name, mode="w"):
        archive = self.root / name
        content = b"FICTIONAL TAR PAYLOAD\n"
        with tarfile.open(archive, mode) as source:
            member = tarfile.TarInfo("folder/example.csv")
            member.size = len(content)
            source.addfile(member, BytesIO(content))
        return archive, content

    def inspect(self, archive, named_kind):
        item = backend.ArchiveSet(archive, named_kind, (archive,))
        manifest = backend.inspect_set(item)
        self.assertIs(manifest.archive_set, item)
        self.assertEqual(manifest.kind, named_kind)
        return manifest

    def seven_listing(self):
        return (b"7-Zip fixture\n\n--\nPath = fictional.zip\nType = 7z\n\n----------\n"
                b"Path = folder/example.csv\nSize = 4\nEncrypted = -\n\n")

    def test_7z_signature_in_zip_uses_7zip_without_renaming_source_or_changing_identity(self):
        archive = self.root / "fictional.zip"
        original = b"7z\xbc\xaf\x27\x1c" + b"synthetic metadata fixture"
        archive.write_bytes(original)
        with patch.object(backend.shutil, "which", return_value="7zz"), patch.object(
                backend, "_run_listing", return_value=self.seven_listing()) as listing:
            manifest = self.inspect(archive, "zip")
        self.assertEqual(manifest.backend, "7zip")
        self.assertEqual(manifest.native_format, "7z")
        self.assertEqual(manifest.members, (backend.ArchiveMember("folder/example.csv", False, 4),))
        self.assertIn("-t7z", listing.call_args.args[0])
        self.assertEqual(listing.call_args.args[0][-2:], ["--", str(archive)])
        self.assertEqual(archive.read_bytes(), original)
        self.assertFalse((self.root / "fictional.7z").exists())

    def test_misnamed_7z_extraction_explicitly_uses_the_same_native_format_as_listing(self):
        archive = self.root / "fictional.zip"
        original = b"7z\xbc\xaf\x27\x1c" + b"synthetic metadata fixture"
        archive.write_bytes(original)
        with patch.object(backend.shutil, "which", return_value="7zz"), patch.object(
                backend, "_run_listing", return_value=self.seven_listing()):
            manifest = self.inspect(archive, "zip")
        output = self.root / "output"

        def extract(command, **options):
            self.assertEqual(command[:2], ["7zz", "x"])
            self.assertIn("-t7z", command)
            self.assertIn("-o" + str(output), command)
            self.assertEqual(command[-2:], ["--", str(archive)])
            (output / "folder").mkdir()
            (output / "folder/example.csv").write_bytes(b"DATA")
            options["stdout"].write(b"Everything is Ok\n")
            return SimpleNamespace(returncode=0)

        with patch.object(backend.subprocess, "run", side_effect=extract) as run:
            backend.extract_set(manifest, output, self.root / "extract.log")
        run.assert_called_once()
        self.assertEqual((output / "folder/example.csv").read_bytes(), b"DATA")
        self.assertEqual(archive.read_bytes(), original)

    def test_adulterated_native_format_is_refused_before_any_tool_or_output(self):
        archive = self.zip("fictional.zip")
        original = archive.read_bytes()
        item = backend.ArchiveSet(archive, "zip", (archive,))
        size = len(b"code|name\n001|FICTIONAL\n")
        members = (backend.ArchiveMember("folder/example.csv", False, size),)
        for index, (reader, native_format) in enumerate((("7zip", "zip"), ("zip", "7z"))):
            with self.subTest(reader=reader, native_format=native_format):
                manifest = backend.ArchiveManifest(item, members, size, reader, "7zz", native_format)
                output = self.root / f"refused-{index}"
                with patch.object(backend.subprocess, "run", side_effect=AssertionError("Invalid manifest cannot run tools")), self.assertRaises(
                        backend.ArchiveBackendError):
                    backend.extract_set(manifest, output, self.root / "extract.log")
                self.assertFalse(output.exists())
        self.assertEqual(archive.read_bytes(), original)

    def test_zip_signature_in_7z_is_really_extracted_with_zip_crc_validation(self):
        archive = self.zip("fictional.7z")
        original = archive.read_bytes()
        manifest = self.inspect(archive, "7z")
        self.assertEqual(manifest.backend, "zip")
        output = self.root / "output"
        with patch.object(backend.subprocess, "run", side_effect=AssertionError("No external tool needed")):
            backend.extract_set(manifest, output, self.root / "extract.log")
        self.assertEqual((output / "folder/example.csv").read_bytes(), b"code|name\n001|FICTIONAL\n")
        self.assertEqual(archive.read_bytes(), original)

    def test_tar_signature_in_zip_is_really_extracted(self):
        archive, content = self.tar("fictional.zip")
        manifest = self.inspect(archive, "zip")
        self.assertEqual(manifest.backend, "tar")
        output = self.root / "output"
        backend.extract_set(manifest, output, self.root / "extract.log")
        self.assertEqual((output / "folder/example.csv").read_bytes(), content)
        self.assertTrue(archive.is_file())

    def test_gzip_signature_in_zip_uses_actual_compression_for_inspection_and_extraction(self):
        archive = self.root / "fictional.zip"
        content = b"FICTIONAL FREE TEXT\n"
        original = gzip.compress(content)
        archive.write_bytes(original)
        manifest = self.inspect(archive, "zip")
        self.assertEqual(manifest.backend, "gzip")
        self.assertEqual(manifest.expanded_bytes, len(content))
        output = self.root / "output"
        backend.extract_set(manifest, output, self.root / "extract.log")
        self.assertEqual([path.read_bytes() for path in output.iterdir()], [content])
        self.assertEqual(archive.read_bytes(), original)

    def test_explicit_compressed_tar_keeps_tar_reader_and_inner_members(self):
        wrappers = (("data.tar.gz", "w:gz"), ("data.tgz", "w:gz"),
                    ("data.tar.bz2", "w:bz2"), ("data.tbz", "w:bz2"), ("data.tbz2", "w:bz2"),
                    ("data.tar.xz", "w:xz"), ("data.txz", "w:xz"))
        for name, mode in wrappers:
            with self.subTest(name=name):
                archive, content = self.tar(name, mode)
                manifest = self.inspect(archive, "tar")
                self.assertEqual(manifest.backend, "tar")
                self.assertEqual(manifest.members, (backend.ArchiveMember("folder/example.csv", False, len(content)),))

    def test_unrelated_signature_still_overrides_a_compressed_tar_suffix(self):
        archive = self.root / "fictional.tar.gz"
        archive.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"fictional fixture")
        with patch.object(backend.shutil, "which", return_value="7zz"), patch.object(
                backend, "_run_listing", return_value=self.seven_listing()):
            manifest = self.inspect(archive, "tar")
        self.assertEqual(manifest.backend, "7zip")

    def test_split_families_keep_group_reader_even_for_single_discovered_volume(self):
        cases = (("single.7z.001", "split"), ("single.zip.001", "split"),
                 ("single.part001.rar", "rar"))
        for name, kind in cases:
            with self.subTest(name=name):
                archive = self.zip(name)
                item = backend.ArchiveSet(archive, kind, (archive,))
                with patch.object(backend, "_magic_kind", side_effect=AssertionError("No reclassification of split families")):
                    if kind == "rar":
                        with patch.object(backend, "_rar_members", return_value=([], "unrar")) as listing:
                            manifest = backend.inspect_set(item)
                        self.assertEqual(manifest.backend, "unrar")
                    else:
                        with patch.object(backend, "_seven_members", return_value=([], "7zz")) as listing:
                            manifest = backend.inspect_set(item)
                        self.assertEqual(manifest.backend, "7zip")
                listing.assert_called_once()
                self.assertIs(manifest.archive_set, item)
                self.assertIsNone(manifest.native_format)

    def test_multiple_volumes_are_not_reclassified_from_the_first_header(self):
        first = self.zip("split.zip")
        second = self.root / "split.z01"
        second.write_bytes(b"fictional volume")
        item = backend.ArchiveSet(first, "zip-split", (second, first))
        with patch.object(backend, "_magic_kind", side_effect=AssertionError("Whole group must be validated")), patch.object(
                backend, "_seven_members", return_value=([], "7zz")):
            manifest = backend.inspect_set(item)
        self.assertIs(manifest.archive_set, item)
        self.assertEqual(manifest.backend, "7zip")
        self.assertIsNone(manifest.native_format)
        self.assertEqual(manifest.volumes, (second, first))

    def test_final_container_extensions_are_not_probed_or_discovered_as_archives(self):
        for extension in ("xlsx", "docx", "epub", "apk"):
            archive = self.zip("document." + extension)
            with self.subTest(extension=extension), patch.object(
                    backend, "_magic_kind", side_effect=AssertionError("Final containers remain final files")):
                self.assertFalse(backend.recognized_archive(archive))
                manifest = self.inspect(archive, "zip")
                self.assertEqual(manifest.backend, "zip")
        self.assertEqual(backend.discover_sets(self.root), [])

    def test_unknown_signature_retains_strict_format_error_instead_of_trying_other_tools(self):
        archive = self.root / "broken.zip"
        content = b"fictional non-archive contents"
        archive.write_bytes(content)
        with patch.object(backend.subprocess, "run", side_effect=AssertionError("No blind fallback")), self.assertRaises(
                backend.ArchiveBackendError) as caught:
            self.inspect(archive, "zip")
        self.assertEqual(caught.exception.details["exception"], "ArchiveError")
        self.assertEqual(archive.read_bytes(), content)

    def test_misnamed_zip_still_refuses_unsafe_member_paths(self):
        archive = self.zip("unsafe.7z", member="../escape.csv")
        original = archive.read_bytes()
        with patch.object(backend.subprocess, "run", side_effect=AssertionError("No external fallback")), self.assertRaises(
                backend.ArchiveBackendError):
            self.inspect(archive, "7z")
        self.assertEqual(archive.read_bytes(), original)
        self.assertFalse((self.root.parent / "escape.csv").exists())

    def test_misnamed_zip_crc_failure_is_preserved_without_fallback_or_publication(self):
        archive = self.zip("broken.rar")
        raw = bytearray(archive.read_bytes())
        position = raw.index(b"PK\x03\x04")
        name_size, extra_size = struct.unpack_from("<HH", raw, position + 26)
        raw[position + 30 + name_size + extra_size] ^= 1
        archive.write_bytes(raw)
        manifest = self.inspect(archive, "rar")
        self.assertEqual(manifest.backend, "zip")
        output = self.root / "output"
        with patch.object(backend.subprocess, "run", side_effect=AssertionError("CRC failure cannot switch readers")), self.assertRaises(
                backend.ArchiveBackendError) as caught:
            backend.extract_set(manifest, output, self.root / "extract.log")
        self.assertEqual(caught.exception.details["reason"], "crc_mismatch")
        self.assertEqual(archive.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
