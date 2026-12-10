from contextlib import closing, ExitStack
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import prefetch_sqlite as prefetcher


class PrefetchParserTests(unittest.TestCase):
    def test_pread64_syscall_preserves_fd_count_and_offset(self):
        sample = "17 0x7 0x7f0000000000 0x1000 0x12345000 0x0 0x0 0x7fff00000000 0x7f0000000010"
        self.assertEqual(prefetcher.parse_syscall(sample), (7, 4096, 0x12345000))

    def test_nonread_running_and_malformed_samples_are_not_prefetched(self):
        samples = ("running", "", "17", "17 bad 0x123 0x1000 0x1000", "0 0x7 0x123 0x1000 0x1000 0 0 0 0",
                   "17 -1 0x123 0x1000 0x1000 0 0 0 0", "17 7 0x123 0 4096 0 0 0 0",
                   "17 7 0x123 4096 -1 0 0 0 0")
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertIsNone(prefetcher.parse_syscall(sample))

    def test_windows_cover_current_offset_then_previous_window(self):
        self.assertEqual(prefetcher.window_ranges(34, 100, 16), [(32, 48), (16, 32)])
        self.assertEqual(prefetcher.window_ranges(0, 100, 16), [(0, 16)])
        self.assertEqual(prefetcher.window_ranges(99, 100, 16), [(96, 100), (80, 96)])

    def test_windows_are_bounded_disjoint_and_never_past_eof(self):
        for size in (1, 15, 16, 17, 100):
            for window in (1, 8, 16, 32):
                for offset in range(size):
                    ranges = prefetcher.window_ranges(offset, size, window)
                    self.assertTrue(1 <= len(ranges) <= 2)
                    self.assertTrue(ranges[0][0] <= offset < ranges[0][1])
                    self.assertTrue(all(0 <= start < end <= size and end - start <= window for start, end in ranges))
                    self.assertLessEqual(sum(end - start for start, end in ranges), 2 * window)
                    if len(ranges) == 2:
                        self.assertEqual(ranges[1][1], ranges[0][0])

    def test_process_start_handles_parentheses_inside_command_name(self):
        stat = b"42 (worker \xff ) unusual)) S " + " ".join(str(number) for number in range(4, 23)).encode("ascii")
        with patch.object(Path, "read_bytes", return_value=stat):
            self.assertEqual(prefetcher.process_start(42), "22")

    def test_cli_help_is_available_without_linux_proc(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "prefetch_sqlite.py"
        completed = subprocess.run([sys.executable, str(script), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--pid", completed.stdout)
        self.assertIn("--database", completed.stdout)


class PrefetchSafetyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.database = self.root / "indice-ficticio.sqlite"
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE ficticio(valor BLOB)")
            connection.execute("INSERT INTO ficticio VALUES (?)", (b"PRIVATE_SYNTHETIC_PAYLOAD" + b"x" * (9 * prefetcher.MIB),))
            connection.commit()
        self.before = hashlib.sha256(self.database.read_bytes()).digest()

    def run_helper(self, *, samples=None, process_identity=None, after_read=None, stop_event=None):
        clock = SimpleNamespace(now=0.0)
        reads, events = [], []
        samples = iter(samples or [(7, 4096, 8 * prefetcher.MIB),
                                   (7, 4096, 7 * prefetcher.MIB),
                                   (7, 4096, 6 * prefetcher.MIB)])
        previous_sample = [None]

        def sample(pid, identity):
            previous_sample[0] = next(samples, previous_sample[0])
            return previous_sample[0]

        def sleep(seconds):
            clock.now += max(float(seconds), 0.001)

        def pread(descriptor, count, offset):
            descriptor_stat = os.fstat(descriptor)
            source_stat = self.database.stat()
            self.assertEqual((descriptor_stat.st_dev, descriptor_stat.st_ino), (source_stat.st_dev, source_stat.st_ino))
            with self.database.open("rb") as stream:
                stream.seek(offset)
                block = stream.read(count)
            reads.append((offset, len(block)))
            if after_read is not None and not (offset == 0 and count == 16):
                after_read()
            return block

        original_open = os.open
        with ExitStack() as stack:
            stack.enter_context(patch.object(prefetcher, "_supported_platform", return_value=True))
            stack.enter_context(patch.object(prefetcher, "process_start", side_effect=process_identity or (lambda pid: "123")))
            stack.enter_context(patch.object(prefetcher, "_read_sample", side_effect=sample))
            stack.enter_context(patch.object(prefetcher, "_read_rchar", side_effect=lambda pid: 1000 + int(clock.now * 1000)))
            stack.enter_context(patch.object(prefetcher.time, "monotonic", side_effect=lambda: clock.now))
            stack.enter_context(patch.object(prefetcher.time, "sleep", side_effect=sleep))
            stack.enter_context(patch.object(prefetcher.os, "pread", side_effect=pread, create=True))
            opened = stack.enter_context(patch.object(prefetcher.os, "open", wraps=original_open))
            summary = prefetcher.prefetch(42, self.database, seconds=1, window_mib=4,
                                          progress=events.append, stop_event=stop_event)
        for call in opened.call_args_list:
            flags = call.args[1]
            self.assertEqual(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND), 0)
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).digest(), self.before)
        self.assertNotIn("PRIVATE_SYNTHETIC_PAYLOAD", json.dumps(events))
        self.assertEqual(reads[0], (0, 16))
        return summary, reads[1:], events

    def test_descending_prefetch_is_read_only_bounded_and_reports_importer_counter(self):
        result, reads, events = self.run_helper()
        self.assertEqual(result["reason"], "deadline")
        self.assertTrue(result["descending_confirmed"])
        self.assertGreater(result["prefetched_bytes"], prefetcher.MIB)
        self.assertEqual(result["prefetched_bytes"], sum(count for _, count in reads))
        size = self.database.stat().st_size
        self.assertTrue(all(0 <= offset < size and 0 < count <= prefetcher.MIB and offset + count <= size for offset, count in reads))
        self.assertLessEqual(result["prefetched_bytes"], 8 * prefetcher.MIB)
        self.assertEqual(result["importer_rchar_baseline"], 1000)
        self.assertAlmostEqual(result["importer_read_chars"], result["elapsed_seconds"] * 1000, delta=2)
        self.assertAlmostEqual(result["importer_read_chars_per_second"], 1000, delta=2)
        self.assertEqual(result["importer_mib_per_second"], round(result["importer_read_chars_per_second"] / prefetcher.MIB, 3))
        self.assertLess(result["importer_read_chars"], result["prefetched_bytes"])
        self.assertEqual(events[0]["stage"], "prefetch_starting")
        self.assertEqual(events[-1]["stage"], "prefetch_complete")
        self.assertEqual(events[-1], result)

    def test_unmatched_or_nonread_samples_never_read_database_windows(self):
        result, reads, _ = self.run_helper(samples=[None])
        self.assertEqual(result["prefetched_bytes"], 0)
        self.assertFalse(result["descending_confirmed"])
        self.assertEqual(reads, [])

    def test_process_identity_change_stops_before_any_window_read(self):
        calls = [0]

        def identity(pid):
            calls[0] += 1
            return "123" if calls[0] == 1 else "456"

        result, reads, _ = self.run_helper(process_identity=identity)
        self.assertEqual(result["reason"], "process_changed")
        self.assertEqual(reads, [])

    def test_process_exit_stops_before_any_window_read(self):
        calls = [0]

        def identity(pid):
            calls[0] += 1
            if calls[0] > 1:
                raise FileNotFoundError
            return "123"

        result, reads, _ = self.run_helper(process_identity=identity)
        self.assertEqual(result["reason"], "process_ended")
        self.assertEqual(reads, [])

    def test_database_mtime_change_stops_within_current_window(self):
        def changed():
            value = self.database.stat()
            os.utime(self.database, ns=(value.st_atime_ns, value.st_mtime_ns + 1000000000))

        result, reads, _ = self.run_helper(after_read=changed)
        self.assertEqual(result["reason"], "database_changed")
        self.assertEqual(len(reads), 1)

    def test_process_identity_change_during_window_stops_further_reads(self):
        changed = [False]
        result, reads, _ = self.run_helper(process_identity=lambda pid: "456" if changed[0] else "123",
                                          after_read=lambda: changed.__setitem__(0, True))
        self.assertEqual(result["reason"], "process_changed")
        self.assertEqual(len(reads), 1)

    def test_forward_scan_is_not_warmed_and_stops_after_confirmed_direction_change(self):
        result, reads, _ = self.run_helper(samples=[(7, 4096, offset * prefetcher.MIB) for offset in (1, 2, 3, 4)])
        self.assertEqual(result["reason"], "forward_scan")
        self.assertEqual(reads, [])

    def test_sample_from_different_inode_is_ignored(self):
        identity = prefetcher._identity(self.database.stat())
        wrong_file = SimpleNamespace(st_dev=identity[0], st_ino=identity[1] + 1, st_mode=stat.S_IFREG)
        with patch.object(Path, "read_text", return_value="17 7 0x123 4096 1048576 0 0 0 0"):
            with patch.object(prefetcher.os, "stat", return_value=wrong_file):
                self.assertIsNone(prefetcher._read_sample(42, identity))

    def test_pre_set_cancel_event_stops_before_any_window_read(self):
        stopped = Event()
        stopped.set()
        result, reads, events = self.run_helper(stop_event=stopped)
        self.assertEqual(result["reason"], "cancelled")
        self.assertEqual(result["prefetched_bytes"], 0)
        self.assertEqual(reads, [])
        self.assertFalse(result["descending_confirmed"])
        self.assertEqual([event["stage"] for event in events], ["prefetch_starting", "prefetch_complete"])

    def test_cancel_during_window_closes_descriptor_after_current_read_and_preserves_database(self):
        stopped = Event()
        with patch.object(prefetcher.os, "close", wraps=os.close) as close:
            result, reads, _events = self.run_helper(stop_event=stopped, after_read=stopped.set)
        self.assertEqual(result["reason"], "cancelled")
        self.assertEqual(len(reads), 1)
        self.assertEqual(result["prefetched_bytes"], reads[0][1])
        close.assert_called_once()
        with self.assertRaises(OSError):
            os.fstat(close.call_args.args[0])

    def test_cancel_during_poll_wait_wakes_without_warming_any_window(self):
        stopped = Event()

        def cancel_wait(delay):
            self.assertGreaterEqual(delay, 0)
            self.assertLessEqual(delay, 0.05)
            stopped.set()
            return True

        with patch.object(stopped, "wait", side_effect=cancel_wait) as wait:
            result, reads, _events = self.run_helper(samples=[None], stop_event=stopped)
        self.assertEqual(result["reason"], "cancelled")
        self.assertEqual(reads, [])
        wait.assert_called_once()

    def test_invalid_cancel_events_are_rejected_before_opening_process_or_database(self):
        values = [True, object(), SimpleNamespace(is_set=False, wait=lambda delay: False),
                  SimpleNamespace(is_set=lambda: False, wait=None)]
        with patch.object(prefetcher, "_supported_platform", return_value=True), \
                patch.object(prefetcher, "process_start") as process, \
                patch.object(prefetcher.os, "open") as opened:
            for value in values:
                with self.subTest(value=type(value).__name__), self.assertRaises(prefetcher.PrefetchError) as caught:
                    prefetcher.prefetch(42, self.database, stop_event=value)
                self.assertNotIn("PRIVATE_SYNTHETIC_PAYLOAD", str(caught.exception))
        process.assert_not_called()
        opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
