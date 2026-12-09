"""Debug allocator findings expose fixed codes, never memory or source values."""
import json
import os
import signal
import sys
import unittest
from unittest.mock import patch

from leitor_dados import acervo_excel_check as check
from leitor_dados import acervo_isolation as isolation
from leitor_dados.acervo_types import AcervoReadError
from tests import test_acervo_excel_check as fixtures


class AllocatorFindingsTests(unittest.TestCase):
    setUp = fixtures.AcervoExcelCheckTests.setUp
    add_source = fixtures.AcervoExcelCheckTests.add_source
    item = staticmethod(fixtures.AcervoExcelCheckTests.item)

    def test_exact_official_debug_allocator_messages_are_fixed_deduplicated_codes(self):
        diagnostic = (
            "Debug memory block at address p=0x1234: API 'm'\n"
            "    Data at p: 50 52 49 56 41 54 45\n"
            "Fatal Python error: _PyMem_DebugRawFree: bad leading pad byte\n"
            "Fatal Python error: _PyMem_DebugRawRealloc: bad trailing pad byte\n"
            "Fatal Python error: _PyMem_DebugRawFree: bad ID: Allocated using API 'm', verified using API 'o'\n"
            "Fatal Python error: _PyMem_DebugMalloc: Python memory allocator called without holding the GIL\n"
            "Fatal Python error: _PyMem_DebugRawRealloc: bad trailing pad byte\n")
        self.assertEqual(check._allocator_findings(diagnostic),
                         ["allocator_api_mismatch", "allocator_gil_missing", "forbidden_preceding", "forbidden_trailing"])

    def test_messages_unknown_functions_partial_markers_and_private_text_are_ignored(self):
        cases = [
            "FICTITIOUS PRIVATE CELL: bad trailing pad byte",
            "Warning: Fatal Python error: _PyMem_DebugRawFree: bad trailing pad byte",
            "Fatal Python error: ArbitraryPrivateFunction: bad trailing pad byte",
            "Fatal Python error: _PyMem_DebugRawFree: bad trailing pad byte PRIVATE",
            "Fatal Python error: _PyMem_DebugRawFree: bad ID: Allocated using API 'PRIVATE', verified using API 'o'",
            "Fatal Python error: _PyMem_DebugRawFree: bad ID: Allocated using API 'm', verified using API 'UNKNOWN'",
            "Fatal Python error: Segmentation fault",
            "[diagnostic middle omitted]",
            "", "    Data at p: FICTITIOUS PRIVATE BYTES",
        ]
        for diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                self.assertEqual(check._allocator_findings(diagnostic), [])

    def test_findings_are_opt_in_and_raw_failure_is_private_with_database_preserved(self):
        source = self.add_source(2250, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        before = {p: p.read_bytes() for p in (source, self.database)}
        diagnostic = ("FICTITIOUS PRIVATE CELL VALUE AND PATH\n"
                      "Fatal Python error: _PyMem_DebugRawFree: bad trailing pad byte\n"
                      "    Data at p: 50 52 49 56 41 54 45\n")

        def worker(*args, **options):
            yield self.item()
            error = AcervoReadError("FICTITIOUS PRIVATE EXCEPTION ARGUMENT")
            error.details = {"child_exit_code": -6, "signal": 6, "signal_name": "SIGABRT", "diagnostic": diagnostic}
            raise error

        target = self.root.parent / "private-report.json"
        events = []
        with patch.object(check, "isolated_source", side_effect=worker):
            default = check.check_pending_excel(self.database)
            explicit = check.check_pending_excel(self.database, private_report=target, progress=events.append)
        self.assertNotIn("allocator_findings", default["sources"][0])
        self.assertEqual(explicit["sources"][0]["allocator_findings"], ["forbidden_trailing"])
        self.assertEqual(json.loads(target.read_text())["sources"][0]["details"]["diagnostic"], diagnostic)
        public = json.dumps([default, explicit, events])
        for private in ("FICTITIOUS PRIVATE", "50 52 49", "bad trailing pad byte", "diagnostic"):
            self.assertNotIn(private, public)
        for path, original in before.items():
            self.assertEqual(path.read_bytes(), original)

    @unittest.skipUnless(sys.platform.startswith("linux") and sys.version_info[:2] == (3, 12),
                         "Controlled CPython 3.12 Linux debug-allocator child")
    def test_real_wrong_api_and_bad_padding_abort_only_children_without_printing_memory(self):
        source = self.add_source(2250, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        before = {p: p.read_bytes() for p in (source, self.database)}
        worker = self.root.parent / "trusted_allocator_fixture.py"
        prefix = (
            "import ctypes,resource,sys\n"
            "resource.setrlimit(resource.RLIMIT_CORE,(0,0))\n"
            "sys.stdin.buffer.readline()\n"
            "allocate=ctypes.pythonapi.PyMem_Malloc\n"
            "allocate.argtypes=[ctypes.c_size_t]\n"
            "allocate.restype=ctypes.c_void_p\n"
            "payload=b'FICTITIOUS_PRIVATE_CELL_BYTES'\n"
            "pointer=allocate(len(payload))\n"
            "if not pointer: raise MemoryError\n"
            "ctypes.memmove(pointer,payload,len(payload))\n")
        cases = [
            ("allocator_api_mismatch", "PyObject_Free", "", "Allocated using API 'm', verified using API 'o'"),
            ("forbidden_trailing", "PyMem_Free", "ctypes.c_ubyte.from_address(pointer+len(payload)).value=0\n",
             "bad trailing pad byte"),
        ]
        for code, api, corrupt, expected_private in cases:
            with self.subTest(code=code):
                worker.write_text(prefix + f"release=ctypes.pythonapi.{api}\n"
                                  "release.argtypes=[ctypes.c_void_p]\n"
                                  "release.restype=None\n" + corrupt + "release(pointer)\n", encoding="utf-8")
                target = self.root.parent / f"private-{code}.json"
                events = []
                with patch.dict(os.environ, {"PYTHONMALLOC": "debug", "PYTHONTRACEMALLOC": "5"}), \
                        patch.object(isolation, "_command", return_value=[sys.executable, "-X", "faulthandler", str(worker)]):
                    result = check.check_pending_excel(self.database, private_report=target, progress=events.append)
                self.assertEqual(result["sources"][0]["child_exit_code"], -signal.SIGABRT)
                self.assertEqual(result["sources"][0]["allocator_findings"], [code])
                private = json.loads(target.read_text())["sources"][0]["details"]["diagnostic"]
                self.assertIn("Debug memory block at address", private)
                self.assertIn(expected_private, private)
                public = json.dumps([result, events])
                for value in ("FICTITIOUS_PRIVATE_CELL_BYTES", "Debug memory block", "Data at p:", str(worker), "address p=0x"):
                    self.assertNotIn(value, public)
                for path, original in before.items():
                    self.assertEqual(path.read_bytes(), original)
                self.assertFalse((self.root / "SALVOS").exists())


if __name__ == "__main__":
    unittest.main()
