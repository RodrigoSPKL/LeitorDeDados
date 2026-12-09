"""Private native diagnostics use fictitious inputs and never change controls."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import sysconfig
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from leitor_dados import acervo_diagnostics as diagnostics
from leitor_dados import acervo_excel_check as check
from leitor_dados import acervo_isolation as isolation
from leitor_dados.acervo_types import AcervoReadError
from tests import test_acervo_excel_check as fixtures


PROJECT = Path(__file__).resolve().parents[1]
ELEMENT_TREE = Path(sysconfig.get_path("stdlib")) / "xml" / "etree" / "ElementTree.py"
TRACE = ('FICTITIOUS PRIVATE WARNING AND CELL VALUE\n'
         'Fatal Python error: Segmentation fault\n\n'
         'Current thread 0x00000001 (most recent call first):\n'
         '  Garbage-collecting\n'
         f'  File "{ELEMENT_TREE}", line 1291 in iterator\n'
         f'  File "{check.__file__}", line 35 in check_pending_excel\n'
         f'  File "{check.__file__}", line 7 in <genexpr>\n'
         '\nFICTITIOUS PRIVATE MESSAGE WITH SOURCE PATH\n')


class ExcelPrivateReportTests(unittest.TestCase):
    setUp = fixtures.AcervoExcelCheckTests.setUp
    add_source = fixtures.AcervoExcelCheckTests.add_source
    make_xlsx = fixtures.AcervoExcelCheckTests.make_xlsx
    item = staticmethod(fixtures.AcervoExcelCheckTests.item)

    def target(self):
        return self.root.parent / "private-diagnostics" / "fictitious-native.json"

    def failing_worker(self, path, **options):
        self.assertTrue(options["diagnostic_head_tail"])
        self.assertIsNone(options["checkpoint"])
        yield self.item()
        error = AcervoReadError("FICTITIOUS PRIVATE ERROR MESSAGE")
        error.details = {"child_exit_code": -11, "signal": 11, "signal_name": "SIGSEGV",
                         "protocol_error": "missing_completion", "diagnostic": TRACE,
                         "diagnostic_bytes": len(TRACE.encode()), "diagnostic_truncated": False,
                         "diagnostic_layout": "complete"}
        raise error

    def test_sigsegv_trace_persists_privately_and_stdout_has_only_frame_metadata(self):
        source = self.add_source(2231, "FICTITIOUS PRIVATE SOURCE.xlsx", b"FICTITIOUS SOURCE")
        originals = {p: p.read_bytes() for p in (self.database, source)}
        events = []
        with patch.object(check, "isolated_source", side_effect=self.failing_worker):
            result = check.check_pending_excel(self.database, source_ids=[2231], xml_backend="python",
                                               private_report=self.target(), progress=events.append)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["sources"][0]["child_exit_code"], -11)
        self.assertEqual(result["sources"][0]["rows"], 1)
        self.assertTrue(result["sources"][0]["native_garbage_collecting"])
        frames = result["sources"][0]["native_frames"]
        self.assertEqual(frames[0], {"file": "ElementTree.py", "line": 1291, "function": "iterator"})
        self.assertEqual(frames[-1]["function"], "<genexpr>")
        private = json.loads(self.target().read_text())
        self.assertEqual(private["sources"][0]["details"]["diagnostic"], TRACE)
        self.assertEqual(private["runtime"]["pointer_bits"], 64 if sys.maxsize > 2**32 else 32)
        compact = json.dumps([result, events])
        for value in ("FICTITIOUS PRIVATE", str(ELEMENT_TREE.parent), str(source), "diagnostic_bytes", "argv"):
            self.assertNotIn(value, compact)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.target().stat().st_mode), 0o600)
        for path, before in originals.items():
            self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.root / "SALVOS").exists())
        self.assertFalse(list(self.target().parent.glob(".diagnostico-*.tmp")))

    def test_unsafe_existing_or_ingested_destinations_refuse_before_a_worker(self):
        source = self.add_source(1, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        existing = self.root.parent / "existing.json"
        existing.write_bytes(b"EXISTING MUST NOT CHANGE")
        blocker = self.root.parent / "not-a-directory"
        blocker.write_bytes(b"PARENT MUST NOT CHANGE")
        targets = [existing, self.root / "trace.json", self.root / "SALVOS" / "trace.json",
                   self.root.parent / "report.sqlite", blocker / "report.json"]
        originals = {p: p.read_bytes() for p in (source, self.database, existing, blocker)}
        for target in targets:
            with self.subTest(target=target), patch.object(check, "isolated_source") as worker:
                with self.assertRaises(check.AcervoExcelCheckError):
                    check.check_pending_excel(self.database, private_report=target)
                worker.assert_not_called()
        for path, before in originals.items():
            self.assertEqual(path.read_bytes(), before)

    def test_symlink_parent_is_rejected_before_a_worker(self):
        self.add_source(1, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        link = self.root.parent / "linked"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks unavailable")
        with patch.object(check, "isolated_source") as worker:
            with self.assertRaises(check.AcervoExcelCheckError) as caught:
                check.check_pending_excel(self.database, private_report=link / "trace.json")
            self.assertEqual(caught.exception.reason, "unsafe_private_report")
            worker.assert_not_called()

    def test_sidecar_database_and_source_are_preserved_without_creating_report(self):
        source = self.add_source(1, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.database) + suffix)
            sidecar.write_bytes(b"FICTITIOUS SIDECAR")
            originals = {p: p.read_bytes() for p in (self.database, sidecar, source)}
            with self.subTest(suffix=suffix), patch.object(check, "isolated_source") as worker:
                with self.assertRaises(check.AcervoExcelCheckError) as caught:
                    check.check_pending_excel(self.database, private_report=self.target())
                self.assertEqual(caught.exception.reason, "sidecar_present")
                worker.assert_not_called()
            for path, before in originals.items():
                self.assertEqual(path.read_bytes(), before)
            self.assertFalse(self.target().parent.exists())
            sidecar.unlink()

    def test_output_created_during_a_worker_is_never_overwritten(self):
        self.add_source(1, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        self.target().parent.mkdir()
        original_database = self.database.read_bytes()

        def worker(*args, **options):
            self.target().write_bytes(b"INTERVENING REPORT")
            yield self.item(done=True, ordinal=0)

        with patch.object(check, "isolated_source", side_effect=worker):
            with self.assertRaises(check.AcervoExcelCheckError) as caught:
                check.check_pending_excel(self.database, private_report=self.target())
        self.assertEqual(caught.exception.reason, "private_report_exists")
        self.assertEqual(self.target().read_bytes(), b"INTERVENING REPORT")
        self.assertEqual(self.database.read_bytes(), original_database)

    def test_destination_created_while_waiting_for_lock_refuses_before_a_worker(self):
        self.add_source(1, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        self.target().parent.mkdir()
        original_lock = check._lock

        @contextmanager
        def intervening_lock(path):
            with original_lock(path):
                self.target().write_bytes(b"CREATED WHILE WAITING")
                yield

        with patch.object(check, "_lock", side_effect=intervening_lock), \
                patch.object(check, "isolated_source") as worker:
            with self.assertRaises(check.AcervoExcelCheckError):
                check.check_pending_excel(self.database, private_report=self.target())
            worker.assert_not_called()
        self.assertEqual(self.target().read_bytes(), b"CREATED WHILE WAITING")

    def test_atomic_publication_collision_keeps_foreign_output_and_cleans_only_own_partial(self):
        source = self.add_source(1, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        originals = {p: p.read_bytes() for p in (self.database, source)}
        publish = diagnostics._publish

        def collide(partial, target):
            target.write_bytes(b"INTERVENING ATOMIC COLLISION")
            publish(partial, target)

        with patch.object(check, "isolated_source", side_effect=self.failing_worker), \
                patch.object(diagnostics, "_publish", side_effect=collide):
            with self.assertRaises(OSError):
                check.check_pending_excel(self.database, private_report=self.target())
        self.assertEqual(self.target().read_bytes(), b"INTERVENING ATOMIC COLLISION")
        self.assertFalse(list(self.target().parent.glob(".diagnostico-*.tmp")))
        for path, before in originals.items():
            self.assertEqual(path.read_bytes(), before)

    def test_expanded_capture_keeps_first_crash_frames_and_last_bytes_with_default_unchanged(self):
        contents = TRACE.encode() + b"FICTITIOUS PRIVATE MIDDLE\n" * 700 + b"FICTITIOUS LAST BYTES"
        process = SimpleNamespace(returncode=-11)
        default = isolation._failure("Private message", process, io.BytesIO(contents)).details
        expanded = isolation._failure("Private message", process, io.BytesIO(contents),
                                      diagnostic_head_tail=True).details
        self.assertNotIn("diagnostic_layout", default)
        self.assertNotIn("Current thread", default["diagnostic"])
        self.assertIn("Current thread", expanded["diagnostic"])
        self.assertTrue(expanded["diagnostic"].endswith("FICTITIOUS LAST BYTES"))
        self.assertTrue(expanded["diagnostic_truncated"])
        self.assertEqual(expanded["diagnostic_bytes"], len(contents))
        self.assertLessEqual(len(expanded["diagnostic"].encode()), check.PRIVATE_DIAGNOSTIC_BYTES)

    def test_summary_ignores_messages_code_lines_extra_threads_and_is_bounded(self):
        self.assertEqual(check._native_trace('  File "/private/a.py", line 1 in private\n'), {})
        trace = ('Current thread 0xabcdef (most recent call first):\n'
                 f'  File "{check.__file__}", line 1 in <listcomp>\n'
                 '    FICTITIOUS PRIVATE CODE MUST NEVER APPEAR\n'
                 '  File "/private/b.py", line 2 in private\n')
        summary = check._native_trace(trace)
        self.assertEqual(summary["native_frames"], [{"file": "acervo_excel_check.py", "line": 1, "function": "<listcomp>"}])
        self.assertNotIn("PRIVATE", json.dumps(summary))
        repeated = ('Current thread 0xabc (most recent call first):\n' +
                    f'  File "{check.__file__}", line 1 in read\n' * 70)
        self.assertEqual(len(check._native_trace(repeated)["native_frames"]), check.NATIVE_FRAME_LIMIT)
        untrusted = 'Current thread 0xabc (most recent call first):\n  File "/private/PRIVATE_VALUE.py", line 1 in private\n'
        self.assertEqual(check._native_trace(untrusted), {})

    def test_real_cli_writes_new_private_report_without_source_cells_or_source_paths_on_stdout(self):
        source = self.add_source(1, "fictitious.xlsx", self.make_xlsx())
        originals = {p: p.read_bytes() for p in (self.database, source)}
        completed = subprocess.run([sys.executable, str(PROJECT / "scripts/verificar_excel_acervo.py"),
                                    "--database", str(self.database), "--source-id", "1",
                                    "--private-report", str(self.target())], capture_output=True, text=True,
                                   stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout.splitlines()[-1])
        self.assertEqual(result["private_report"], str(self.target()))
        self.assertNotIn("FICTITIOUS CELL MUST NOT PRINT", completed.stdout + completed.stderr)
        self.assertNotIn(str(source), completed.stdout + completed.stderr)
        self.assertEqual(json.loads(self.target().read_text())["checked"], 1)
        for path, before in originals.items():
            self.assertEqual(path.read_bytes(), before)

    def test_frame_alias_never_emits_a_private_symlink_basename(self):
        alias = self.root.parent / "FICTITIOUS_PRIVATE_VALUE.py"
        try:
            alias.symlink_to(ELEMENT_TREE)
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks unavailable")
        trace = ('Current thread 0xabc (most recent call first):\n'
                 f'  File "{alias}", line 12 in iterator\n')
        summary = check._native_trace(trace)
        self.assertEqual(summary["native_frames"][0]["file"], "ElementTree.py")
        self.assertNotIn("FICTITIOUS_PRIVATE_VALUE", json.dumps(summary))

    @unittest.skipUnless(os.name == "posix", "POSIX SIGSEGV exit code")
    def test_real_worker_sigsegv_produces_a_persistent_trace_and_parent_survives(self):
        source = self.add_source(1, "fictitious.xlsx", b"FICTITIOUS SOURCE")
        worker = self.root.parent / "trusted_fixture_worker.py"
        worker.write_text("import faulthandler,os,resource,signal,sys\n"
                          "resource.setrlimit(resource.RLIMIT_CORE,(0,0))\n"
                          "sys.stdin.buffer.readline()\n"
                          "faulthandler.enable()\n"
                          "os.kill(os.getpid(),signal.SIGSEGV)\n", encoding="utf-8")
        originals = {p: p.read_bytes() for p in (source, self.database)}
        trusted_roots = (*check._trusted_code_roots(), worker.parent)
        with patch.object(isolation, "_command", return_value=[sys.executable, str(worker)]), \
                patch.object(check, "_trusted_code_roots", return_value=trusted_roots):
            result = check.check_pending_excel(self.database, private_report=self.target())
        self.assertEqual(result["sources"][0]["child_exit_code"], -signal.SIGSEGV)
        self.assertEqual(result["sources"][0]["native_frames"][0]["file"], "trusted_fixture_worker.py")
        self.assertIn("Fatal Python error", json.loads(self.target().read_text())["sources"][0]["details"]["diagnostic"])
        for path, before in originals.items():
            self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
