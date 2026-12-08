"""Native XLSX failures stay inside a worker, with fictitious sources only."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import acervo_isolation as isolation
from leitor_dados.acervo_types import AcervoReadError


class AcervoIsolationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "fictional.xlsx"

    def workbook(self):
        from openpyxl import Workbook
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Fictitious"
        sheet.append(["code", "amount"])
        sheet.append(["0001", 1])
        sheet.append(["0001", "=1+2"])
        sheet.append(["0002", "café"])
        workbook.save(self.source)
        workbook.close()
        return self.source

    def worker(self, body):
        path = self.root / "trusted_test_worker.py"
        path.write_text(
            "import sys, json, struct, os, time, signal\n"
            "sys.stdin.buffer.readline()\n"
            "def frame(value):\n"
            "    raw=json.dumps(value,ensure_ascii=True).encode('utf-8')\n"
            "    sys.stdout.buffer.write(struct.pack('>I',len(raw))+raw)\n"
            "    sys.stdout.buffer.flush()\n" + body,
            encoding="utf-8")
        return [sys.executable, "-u", str(path)]

    def item(self, *, control=False):
        return {"tabela": "" if control else "Fictitious", "tipo": "controle" if control else "registro",
                "dados": None if control else {"code": "0001"}, "conteudo": None,
                "checkpoint": {"kind": "xlsx", "ordinal": 1, "done": control}}

    def test_real_worker_preserves_values_formula_unicode_and_source_bytes(self):
        path = self.workbook()
        digest = hashlib.sha256(path.read_bytes()).digest()
        with closing(isolation.isolated_source(path)) as source:
            records = list(source)
        self.assertEqual([item.tipo for item in records], ["registro"] * 3 + ["controle"])
        self.assertEqual(records[0].dados, {"code": "0001", "amount": 1})
        self.assertEqual(records[1].dados["amount"], {"$excel_formula": "=1+2", "cached": None})
        self.assertEqual(records[2].dados["amount"], "café")
        self.assertEqual(records[-1].checkpoint["ordinal"], 3)
        self.assertTrue(records[-1].checkpoint["done"])
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), digest)
        self.assertFalse(list(self.root.glob("*.sqlite")))

    def test_real_worker_resumes_saved_ordinal_after_previous_worker_closed(self):
        path = self.workbook()
        with closing(isolation.isolated_source(path)) as source:
            first = next(source)
        with closing(isolation.isolated_source(path, checkpoint=first.checkpoint)) as source:
            remaining = list(source)
        self.assertEqual(len(remaining), 3)
        self.assertEqual(remaining[0].dados["amount"], {"$excel_formula": "=1+2", "cached": None})
        self.assertEqual(remaining[-1].checkpoint["ordinal"], 3)

    def test_only_xlsx_is_accepted_before_a_worker_is_started(self):
        self.source.write_bytes(b"fixture")
        with patch.object(isolation.subprocess, "Popen", side_effect=AssertionError("No child for unsupported format")):
            with self.assertRaises(AcervoReadError):
                list(isolation.isolated_source(self.source, kind="text"))

    def test_nonzero_worker_exit_retains_confirmed_prefix_but_no_completion(self):
        self.source.write_bytes(b"fixture")
        command = self.worker("frame(" + repr(self.item()) + ")\n"
                              "sys.stderr.write('Fictional native failure\\n')\n"
                              "sys.stderr.flush()\n"
                              "os._exit(7)\n")
        obtained = []
        with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError) as caught:
            with closing(isolation.isolated_source(self.source)) as source:
                for record in source:
                    obtained.append(record)
        self.assertEqual([item.tipo for item in obtained], ["registro"])
        self.assertEqual(caught.exception.details["child_exit_code"], 7)
        self.assertTrue(self.source.is_file())

    def test_control_is_withheld_if_worker_crashes_after_sending_it(self):
        self.source.write_bytes(b"fixture")
        command = self.worker("frame(" + repr(self.item()) + ")\n"
                              "frame(" + repr(self.item(control=True)) + ")\n"
                              "os._exit(9)\n")
        obtained = []
        with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError):
            with closing(isolation.isolated_source(self.source)) as source:
                for record in source:
                    obtained.append(record)
        self.assertEqual([item.tipo for item in obtained], ["registro"])

    @unittest.skipUnless(os.name == "posix", "POSIX negative signal exit status")
    def test_real_sigsegv_is_reported_without_killing_the_importer(self):
        self.source.write_bytes(b"fixture")
        command = self.worker("import resource\n"
                              "resource.setrlimit(resource.RLIMIT_CORE,(0,0))\n"
                              "os.kill(os.getpid(),signal.SIGSEGV)\n")
        with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError) as caught:
            list(isolation.isolated_source(self.source))
        self.assertEqual(caught.exception.details["child_exit_code"], -signal.SIGSEGV)
        self.assertEqual(caught.exception.details["signal"], signal.SIGSEGV)
        self.assertEqual(self.source.read_bytes(), b"fixture")

    def test_truncated_header_body_oversized_frame_or_invalid_json_are_refused(self):
        self.source.write_bytes(b"fixture")
        bodies = ["sys.stdout.buffer.write(b'xx')\n",
                  "sys.stdout.buffer.write(struct.pack('>I',100)+b'{}')\n",
                  "sys.stdout.buffer.write(struct.pack('>I',isolation_limit))\n".replace(
                      "isolation_limit", str(isolation.MAX_FRAME_BYTES + 1)),
                  "sys.stdout.buffer.write(struct.pack('>I',1)+b'{')\n"]
        for body in bodies:
            with self.subTest(body=body):
                command = self.worker(body + "sys.stdout.buffer.flush()\n")
                with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError):
                    list(isolation.isolated_source(self.source))

    def test_exit_zero_without_final_control_is_still_incomplete(self):
        self.source.write_bytes(b"fixture")
        command = self.worker("frame(" + repr(self.item()) + ")\n")
        obtained = []
        with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError):
            with closing(isolation.isolated_source(self.source)) as source:
                obtained.extend(source)
        self.assertEqual([item.tipo for item in obtained], ["registro"])

    def test_wrong_checkpoint_kind_binary_payload_or_records_after_control_are_refused(self):
        self.source.write_bytes(b"fixture")
        wrong_kind = self.item()
        wrong_kind["checkpoint"] = {"kind": "binary", "ordinal": 1}
        binary = self.item()
        binary["conteudo"] = "unexpected binary payload"
        for records in ([wrong_kind], [binary], [self.item(control=True), self.item()]):
            with self.subTest(records=records):
                command = self.worker("\n".join("frame(" + repr(record) + ")" for record in records) + "\n")
                with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError):
                    list(isolation.isolated_source(self.source))

    def test_skipped_record_or_divergent_completion_ordinal_is_refused(self):
        self.source.write_bytes(b"fixture")
        skipped = self.item()
        skipped["checkpoint"]["ordinal"] = 2
        wrong_end = self.item(control=True)
        wrong_end["checkpoint"]["ordinal"] = 7
        for records in ([skipped], [self.item(), wrong_end]):
            with self.subTest(records=records):
                command = self.worker("\n".join("frame(" + repr(record) + ")" for record in records) + "\n")
                with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError) as caught:
                    list(isolation.isolated_source(self.source))
                self.assertIn(caught.exception.details["protocol_error"], ("record_ordinal", "completion_ordinal"))

    def test_closing_reader_stops_live_child_instead_of_leaking_it(self):
        self.source.write_bytes(b"fixture")
        command = self.worker("frame(" + repr(self.item()) + ")\n"
                              "time.sleep(60)\n")
        original_popen = isolation.subprocess.Popen
        processes = []

        def record_child(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            processes.append(child)
            return child

        with patch.object(isolation, "_command", return_value=command), patch.object(
                isolation.subprocess, "Popen", side_effect=record_child):
            with closing(isolation.isolated_source(self.source)) as source:
                self.assertEqual(next(source).tipo, "registro")
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())


if __name__ == "__main__":
    unittest.main()
