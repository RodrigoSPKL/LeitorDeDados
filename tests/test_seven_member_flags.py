"""Technical 7-Zip refusal flags remain distinct and never copy link targets."""
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import flat_archive_backend as backend


class SevenMemberFlagTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        archive = self.root / "fictional.7z"
        archive.write_bytes(b"SYNTHETIC ARCHIVE METADATA FIXTURE")
        self.group = backend.ArchiveSet(archive, "7z", (archive,))

    @contextmanager
    def listing(self, entry):
        text = "7-Zip fixture\n\n--\nType = 7z\n\n----------\n"
        text += "\n".join(f"{key} = {value}" for key, value in entry.items()) + "\n"
        with patch.object(backend.shutil, "which", return_value="fictional-7z"), patch.object(
                backend, "_run_listing", return_value=text.encode("utf-8")):
            yield

    def rejected(self, entry):
        with self.listing(entry), self.assertRaises(backend.ArchiveBackendError) as caught:
            backend.inspect_set(self.group)
        self.assertEqual(self.group.archive.read_bytes(), b"SYNTHETIC ARCHIVE METADATA FIXTURE")
        return caught.exception

    def test_password_anti_and_stream_flags_are_distinguished_without_extraction(self):
        for flag, reason in (("Encrypted", "encrypted_member"), ("Anti", "anti_item"),
                             ("Alternate Stream", "alternate_stream")):
            with self.subTest(flag=flag), patch.object(backend, "extract_set", side_effect=AssertionError("Must not extract")):
                failure = self.rejected({"Path": "folder/example.csv", "Size": "123", flag: "+"})
                self.assertEqual(failure.details, {"reason": reason, "flag": flag, "member": "folder/example.csv"})

    def test_native_symbolic_and_hard_link_fields_refuse_without_copying_target(self):
        for flag in ("Symbolic Link", "Hard Link"):
            with self.subTest(flag=flag):
                failure = self.rejected({"Path": "folder/link", "Size": "0", flag: "PRIVATE_TARGET_NOT_FOR_REPORT"})
                self.assertEqual(failure.details, {"reason": "link_member", "flag": flag, "member": "folder/link"})
                self.assertNotIn("PRIVATE_TARGET_NOT_FOR_REPORT", json.dumps(failure.details))

    def test_unknown_link_property_is_bounded_in_report(self):
        property_name = "link" + "x" * 5000
        failure = self.rejected({"Path": "folder/link", "Size": "0", property_name: "target"})
        self.assertEqual(failure.details["flag"], "link_property")
        self.assertLess(len(json.dumps(failure.details)), 200)

    def test_negative_flags_leave_normal_file_accepted(self):
        entry = {"Path": "folder/example.csv", "Size": "123", "Encrypted": "-", "Anti": "-", "Alternate Stream": "-"}
        with self.listing(entry):
            manifest = backend.inspect_set(self.group)
        self.assertEqual(manifest.members, (backend.ArchiveMember("folder/example.csv", False, 123),))
        self.assertEqual(manifest.backend, "7zip")

    def test_missing_path_is_omitted_from_flag_diagnostic(self):
        failure = self.rejected({"Size": "0", "Encrypted": "+"})
        self.assertEqual(failure.details, {"reason": "encrypted_member", "flag": "Encrypted"})

    def test_long_or_control_path_is_omitted_from_flag_diagnostic(self):
        for name in ("x" * 4097, "folder/" + "\u00e9" * 2048, "folder/\x1bname"):
            with self.subTest(length=len(name)):
                failure = self.rejected({"Path": name, "Size": "0", "Encrypted": "+"})
                self.assertNotIn("member", failure.details)
                self.assertEqual(failure.details["reason"], "encrypted_member")
                self.assertLess(len(json.dumps(failure.details)), 100)

    def test_special_posix_mode_has_its_own_reason(self):
        failure = self.rejected({"Path": "folder/pipe", "Size": "0", "Attributes": "A prw-r--r--"})
        self.assertEqual(failure.details, {"reason": "special_member", "flag": "Attributes", "member": "folder/pipe"})


if __name__ == "__main__":
    unittest.main()
