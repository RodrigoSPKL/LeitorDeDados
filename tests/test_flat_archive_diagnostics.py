"""Archive failures retain useful causes without publishing damaged payloads."""
from contextlib import redirect_stdout
import errno
import gzip
import io
import json
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from leitor_dados import flat_archive_backend as backend
from leitor_dados import flatten_archives as flat


class FlatArchiveDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def zip_file(self, name="sample.zip"):
        archive = self.root / name
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as source:
            source.writestr("folder/example.txt", b"FICTIONAL PAYLOAD FOR CORRUPTION TEST\n")
        return archive

    def inspect(self, archive, kind="zip"):
        return backend.inspect_set(backend.ArchiveSet(archive, kind, (archive,)))

    def test_crc_failure_retains_exception_and_local_log_and_preserves_archive(self):
        archive = self.zip_file()
        raw = bytearray(archive.read_bytes())
        local = raw.index(b"PK\x03\x04")
        name_size, extra_size = struct.unpack_from("<HH", raw, local + 26)
        raw[local + 30 + name_size + extra_size] ^= 1
        archive.write_bytes(raw)
        manifest = self.inspect(archive)
        log = self.root / "private-logs" / "extract.log"

        with self.assertRaises(backend.ArchiveBackendError) as caught:
            backend.extract_set(manifest, self.root / "pending", log)

        self.assertEqual(caught.exception.details["exception"], "BadZipFile")
        self.assertEqual(caught.exception.details["reason"], "crc_mismatch")
        self.assertEqual(caught.exception.details["log"], str(log))
        self.assertIsInstance(caught.exception.__cause__, zipfile.BadZipFile)
        self.assertIn("CRC", str(caught.exception.__cause__))
        self.assertEqual(archive.read_bytes(), raw)
        self.assertTrue(log.is_file())

    def test_unsupported_zip_compression_is_distinguished_from_crc_failure(self):
        archive = self.zip_file("unsupported.zip")
        raw = bytearray(archive.read_bytes())
        struct.pack_into("<H", raw, raw.index(b"PK\x03\x04") + 8, 99)
        struct.pack_into("<H", raw, raw.index(b"PK\x01\x02") + 10, 99)
        archive.write_bytes(raw)
        manifest = self.inspect(archive)
        log = self.root / "private-logs" / "unsupported.log"

        with self.assertRaises(backend.ArchiveBackendError) as caught:
            backend.extract_set(manifest, self.root / "pending", log)

        self.assertEqual(caught.exception.details["exception"], "NotImplementedError")
        self.assertEqual(caught.exception.details["reason"], "unsupported_feature")
        self.assertEqual(caught.exception.details["compression_method"], 99)
        self.assertEqual(caught.exception.details["log"], str(log))
        self.assertIsInstance(caught.exception.__cause__, NotImplementedError)
        self.assertEqual(archive.read_bytes(), raw)

    def test_zip_listing_failure_keeps_cause_class_without_payload(self):
        archive = self.root / "broken.zip"
        archive.write_bytes(b"PK\x03\x04invalid central directory")

        with self.assertRaises(backend.ArchiveBackendError) as caught:
            self.inspect(archive)

        self.assertEqual(caught.exception.details["exception"], type(caught.exception.__cause__).__name__)
        self.assertNotIn("invalid central directory", json.dumps(caught.exception.details))
        self.assertEqual(archive.read_bytes(), b"PK\x03\x04invalid central directory")

    def test_gzip_crc_failure_during_listing_keeps_badgzipfile_cause(self):
        archive = self.root / "sample.txt.gz"
        raw = bytearray(gzip.compress(b"FICTIONAL GZIP FIXTURE\n"))
        raw[-8] ^= 1
        archive.write_bytes(raw)

        with self.assertRaises(backend.ArchiveBackendError) as caught:
            self.inspect(archive, "gzip")

        self.assertEqual(caught.exception.details["exception"], "BadGzipFile")
        self.assertEqual(caught.exception.details["reason"], "crc_mismatch")
        self.assertIsInstance(caught.exception.__cause__, gzip.BadGzipFile)
        self.assertEqual(archive.read_bytes(), raw)

    def test_inspection_details_reach_console_event_and_persisted_partial_report(self):
        folder = self.root / "input"
        folder.mkdir()
        archive = folder / "fictional.rar"
        archive.write_bytes(b"archive fixture")
        details = {"exception": "PermissionError", "errno": errno.EACCES,
                   "log": "backup/extrair-achatar/logs/fictional.log"}
        failure = backend.ArchiveBackendError("Listagem recusada; arquivo preservado.", details=details)
        events = []

        with patch.object(backend, "inspect_set", side_effect=failure), redirect_stdout(io.StringIO()):
            report = flat.organize_folder(folder, progress=events.append)

        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["failures"][0]["details"], details)
        event = next(item for item in events if item["stage"] == "archive_failed")
        self.assertEqual(event["details"], details)
        saved = folder / "backup" / "extrair-achatar" / "relatorio.json"
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["failures"], report["failures"])
        self.assertEqual(archive.read_bytes(), b"archive fixture")
        self.assertFalse(any(path.is_file() for path in folder.iterdir() if path != archive))

    def test_os_failure_during_extract_retains_errno_for_disk_or_permission_diagnosis(self):
        archive = self.zip_file()
        manifest = self.inspect(archive)
        failure = OSError(errno.ENOSPC, "No space left on device")

        with patch.object(backend, "_copy", side_effect=failure), self.assertRaises(backend.ArchiveBackendError) as caught:
            backend.extract_set(manifest, self.root / "pending", self.root / "extract.log")

        self.assertEqual(caught.exception.details["exception"], "OSError")
        self.assertEqual(caught.exception.details["errno"], errno.ENOSPC)
        self.assertIs(caught.exception.__cause__, failure)
        self.assertTrue(archive.is_file())

    def test_rar_requests_ascii_json_without_recursive_archive_inspection(self):
        archive = self.root / "unicode.rar"
        archive.write_bytes(b"archive fixture")
        listing = {"lsarFormatName": "RAR 5", "lsarProperties": {"XADVolumes": [str(archive)]},
                   "lsarContents": [{"XADFileName": "folder/caf\u00e9.txt", "XADFileSize": 4}]}
        log = self.root / "listing.log"

        with patch.object(backend.shutil, "which", side_effect=lambda name: name), patch.object(
                backend, "_run_listing", return_value=json.dumps(listing, ensure_ascii=True).encode("ascii")) as run:
            manifest = backend.inspect_set(backend.ArchiveSet(archive, "rar", (archive,)), log_path=log)

        command = run.call_args.args[0]
        self.assertIn("-ja", command)
        self.assertIn("-nr", command)
        self.assertEqual(run.call_args.kwargs["log_path"], log)
        self.assertEqual(manifest.members[0].name, "folder/caf\u00e9.txt")

    def test_malformed_rar_json_keeps_parser_coordinates_without_serializing_input(self):
        archive = self.root / "malformed.rar"
        archive.write_bytes(b"archive fixture")
        invalid = b'{"lsarContents":\n ]'
        try:
            json.loads(invalid)
        except json.JSONDecodeError as error:
            expected = error
        log = self.root / "listing.log"

        with patch.object(backend.shutil, "which", side_effect=lambda name: name), patch.object(
                backend, "_run_listing", return_value=invalid), self.assertRaises(backend.ArchiveBackendError) as caught:
            backend.inspect_set(backend.ArchiveSet(archive, "rar", (archive,)), log_path=log)

        details = caught.exception.details
        self.assertEqual(details["exception"], "JSONDecodeError")
        self.assertEqual(details["json_position"], expected.pos)
        self.assertEqual(details["json_line"], expected.lineno)
        self.assertEqual(details["json_column"], expected.colno)
        self.assertNotIn("lsarContents", json.dumps(details))
        self.assertEqual(archive.read_bytes(), b"archive fixture")

    def test_invalid_json_encoding_keeps_byte_coordinates_without_replacement(self):
        archive = self.root / "invalid-encoding.rar"
        archive.write_bytes(b"archive fixture")
        invalid = b'{"name":"\xff"}'

        with patch.object(backend.shutil, "which", side_effect=lambda name: name), patch.object(
                backend, "_run_listing", return_value=invalid), self.assertRaises(backend.ArchiveBackendError) as caught:
            self.inspect(archive, "rar")

        details = caught.exception.details
        self.assertEqual(details["exception"], "UnicodeDecodeError")
        self.assertEqual(details["decode_start"], 9)
        self.assertEqual(details["decode_end"], 10)
        self.assertEqual(details["decode_encoding"], "utf-8")
        self.assertIsInstance(caught.exception.__cause__, UnicodeDecodeError)

    def test_listing_stdout_and_stderr_are_available_in_private_log_on_success(self):
        log = self.root / "private-logs" / "listing.log"
        output = b'{"lsarContents": []}\n'
        diagnostic = b"fictional metadata warning\n"

        def run(command, **options):
            options["stdout"].write(output)
            options["stderr"].write(diagnostic)
            return SimpleNamespace(returncode=0)

        with patch.object(backend.subprocess, "run", side_effect=run):
            result = backend._run_listing(["fictional-lsar", "-ja", "fixture.rar"], log_path=log)

        self.assertEqual(result, output)
        self.assertIn(output, log.read_bytes())
        self.assertIn(diagnostic, log.read_bytes())

    def test_listing_nonzero_exit_retains_code_diagnostic_and_log(self):
        log = self.root / "private-logs" / "failed-listing.log"

        def run(command, **options):
            options["stdout"].write(b"List aborted\n")
            options["stderr"].write(b"Fictional checksum error\n")
            return SimpleNamespace(returncode=3)

        with patch.object(backend.subprocess, "run", side_effect=run), self.assertRaises(backend.ArchiveBackendError) as caught:
            backend._run_listing(["fictional-lsar", "-ja", "fixture.rar"], log_path=log)

        self.assertEqual(caught.exception.details["tool_exit_code"], 3)
        self.assertEqual(caught.exception.details["log"], str(log))
        self.assertIn("checksum", caught.exception.details["diagnostic"])
        self.assertIn(b"List aborted", log.read_bytes())
        self.assertIn(b"checksum error", log.read_bytes())

    def test_inspection_log_cannot_append_to_original_before_listing_or_failure_logging(self):
        archive = self.zip_file()
        original = archive.read_bytes()
        item = backend.ArchiveSet(archive, "zip", (archive,))

        with patch.object(backend, "_inspect_set", side_effect=AssertionError("Must reject before listing")), self.assertRaises(
                backend.ArchiveBackendError):
            backend.inspect_set(item, log_path=archive)

        self.assertEqual(archive.read_bytes(), original)

    def test_failure_to_record_diagnostic_log_does_not_mask_initial_disk_full_error(self):
        archive = self.zip_file()
        item = backend.ArchiveSet(archive, "zip", (archive,))
        log = self.root / "private-logs" / "failed.log"
        initial = OSError(errno.ENOSPC, "No space left on device")
        failed_log = PermissionError(errno.EACCES, "Diagnostic log unavailable")
        original_open = Path.open

        def open_path(path, *args, **options):
            if path == log:
                raise failed_log
            return original_open(path, *args, **options)

        with patch.object(backend, "_inspect_set", side_effect=initial), patch.object(Path, "open", new=open_path), self.assertRaises(
                backend.ArchiveBackendError) as caught:
            backend.inspect_set(item, log_path=log)

        self.assertIs(caught.exception.__cause__, initial)
        self.assertEqual(caught.exception.details["errno"], errno.ENOSPC)
        self.assertEqual(caught.exception.details["log_error"]["errno"], errno.EACCES)
        self.assertEqual(caught.exception.details["log_error"]["exception"], "PermissionError")
        self.assertTrue(archive.is_file())

    def test_listing_failed_log_preserves_backend_exitcode_and_prevents_success_without_log(self):
        log = self.root / "private-logs" / "unwritable.log"
        original_open = Path.open

        def open_path(path, *args, **options):
            if path == log:
                raise OSError(errno.ENOSPC, "No space for diagnostic log")
            return original_open(path, *args, **options)

        for exit_code in (0, 3):
            def run(command, **options):
                options["stdout"].write(b'{"lsarContents": []}\n')
                options["stderr"].write(b"Fictional backend failure\n" if exit_code else b"")
                return SimpleNamespace(returncode=exit_code)

            with self.subTest(exit_code=exit_code), patch.object(Path, "open", new=open_path), patch.object(
                    backend.subprocess, "run", side_effect=run), self.assertRaises(backend.ArchiveBackendError) as caught:
                backend._run_listing(["fictional-lsar", "-ja", "fixture.rar"], log_path=log)

            self.assertEqual(caught.exception.details["tool_exit_code"], exit_code)
            self.assertEqual(caught.exception.details["log_error"]["errno"], errno.ENOSPC)
            if exit_code:
                self.assertIn("backend failure", caught.exception.details["diagnostic"])
            else:
                self.assertIsInstance(caught.exception.__cause__, OSError)

    def test_failed_pending_archive_does_not_prevent_other_archives_on_next_run(self):
        folder = self.root / "input"
        folder.mkdir()
        archive = self.zip_file().rename(folder / "bad.zip")
        raw = bytearray(archive.read_bytes())
        local = raw.index(b"PK\x03\x04")
        name_size, extra_size = struct.unpack_from("<HH", raw, local + 26)
        raw[local + 30 + name_size + extra_size] ^= 1
        archive.write_bytes(raw)
        with zipfile.ZipFile(folder / "good.zip", "w") as source:
            source.writestr("nested/first.txt", b"FICTIONAL FIRST FILE\n")

        with redirect_stdout(io.StringIO()):
            first = flat.organize_folder(folder)

        self.assertEqual(first["status"], "partial")
        self.assertEqual(len(first["failures"]), 1)
        self.assertEqual(first["failures"][0]["archive"], "bad.zip")
        self.assertEqual((folder / "first.txt").read_bytes(), b"FICTIONAL FIRST FILE\n")
        self.assertFalse((folder / "example.txt").exists())
        with zipfile.ZipFile(folder / "new-good.zip", "w") as source:
            source.writestr("other/second.txt", b"FICTIONAL SECOND FILE\n")
        events = []

        with redirect_stdout(io.StringIO()):
            second = flat.organize_folder(folder, progress=events.append)

        self.assertEqual(second["status"], "partial")
        self.assertEqual(len(second["failures"]), 1)
        self.assertEqual(second["failures"][0]["archive"], "bad.zip")
        bad_events = [event for event in events if event["stage"] == "archive_failed" and event["archive"] == "bad.zip"]
        self.assertEqual(len(bad_events), 1)
        self.assertEqual((folder / "second.txt").read_bytes(), b"FICTIONAL SECOND FILE\n")
        self.assertEqual((folder / "first.txt").read_bytes(), b"FICTIONAL FIRST FILE\n")
        self.assertEqual(archive.read_bytes(), raw)
        self.assertFalse((folder / "example.txt").exists())


if __name__ == "__main__":
    unittest.main()
