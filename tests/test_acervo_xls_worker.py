"""XLS worker compatibility with old parser checkpoints and native failures."""
import base64
from contextlib import closing
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

from leitor_dados import acervo_isolation as isolation
from leitor_dados.acervo_types import AcervoReadError
from tests.test_acervo_legacy import _XLS


class AcervoXlsWorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "fictional.xls"
        self.source.write_bytes(zlib.decompress(base64.b64decode(_XLS)))

    def records(self, checkpoint=None):
        with closing(isolation.isolated_source(self.source, kind="xls", checkpoint=checkpoint)) as reader:
            return list(reader)

    def worker(self, body):
        path = self.root / "trusted_test_worker.py"
        path.write_text("import json, struct, sys, os, signal\n"
                        "sys.stdin.buffer.readline()\n"
                        "def frame(value):\n"
                        "    data=json.dumps(value).encode('utf-8')\n"
                        "    sys.stdout.buffer.write(struct.pack('>I',len(data))+data)\n"
                        "    sys.stdout.buffer.flush()\n" + body, encoding="utf-8")
        return [sys.executable, "-u", str(path)]

    @staticmethod
    def item(control=False):
        return {"tabela": "" if control else "Fictitious", "tipo": "controle" if control else "xls",
                "dados": None if control else {"code": "001"}, "conteudo": None,
                "checkpoint": {"kind": "xls", "sheet": 1 if control else 0,
                               "row": 0 if control else 2, "ordinal": 1, "done": control}}

    def test_real_xls_values_duplicates_dates_and_original_bytes_are_preserved(self):
        original = self.source.read_bytes()
        records = self.records()
        self.assertEqual(len(records), 5)
        self.assertEqual([record.tipo for record in records], ["xls"] * 4 + ["controle"])
        self.assertEqual(records[0].dados["code"], "00012")
        self.assertEqual(records[0].dados["when"]["$datetime"], "2024-01-01T00:00:00")
        self.assertTrue(all(value is None for value in records[1].dados.values()))
        self.assertEqual(records[3].dados, {"$colunas": ["same", "same"], "$valores": ["A", "B"]})
        self.assertEqual([record.checkpoint["ordinal"] for record in records], [1, 2, 3, 4, 4])
        self.assertTrue(records[-1].checkpoint["done"])
        self.assertEqual(self.source.read_bytes(), original)

    def test_old_sheet_row_checkpoint_without_ordinal_resumes_the_parser_position(self):
        all_records = self.records()
        old = dict(all_records[0].checkpoint)
        old.pop("ordinal")
        old.pop("done", None)
        remaining = self.records(old)
        self.assertEqual([record.dados for record in remaining], [record.dados for record in all_records[1:]])
        self.assertEqual([record.checkpoint["ordinal"] for record in remaining], [1, 2, 3, 3])
        self.assertEqual(remaining[0].checkpoint["sheet"], all_records[1].checkpoint["sheet"])
        self.assertEqual(remaining[0].checkpoint["row"], all_records[1].checkpoint["row"])

    def test_new_transport_checkpoint_can_resume_after_its_worker_closed(self):
        all_records = self.records()
        with closing(isolation.isolated_source(self.source, kind="xls")) as reader:
            checkpoint = next(reader).checkpoint
        remaining = self.records(checkpoint)
        self.assertEqual(remaining, all_records[1:])

    def test_invalid_xls_positions_are_rejected_before_starting_a_child(self):
        cases = [{"kind": "xls", "sheet": -1, "row": 2},
                 {"kind": "xls", "sheet": 0, "row": True},
                 {"kind": "xlsx", "sheet": 0, "row": 2}]
        for checkpoint in cases:
            with self.subTest(checkpoint=checkpoint), patch.object(
                    isolation.subprocess, "Popen", side_effect=AssertionError("Must not start")):
                with self.assertRaises(AcervoReadError):
                    self.records(checkpoint)

    def test_xls_nonzero_exit_preserves_prefix_without_exposing_completion(self):
        command = self.worker("frame(" + repr(self.item()) + ")\nos._exit(7)\n")
        records = []
        with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError) as caught:
            with closing(isolation.isolated_source(self.source, kind="xls")) as reader:
                records.extend(reader)
        self.assertEqual([record.tipo for record in records], ["xls"])
        self.assertEqual(caught.exception.details["worker"], "xls")
        self.assertEqual(caught.exception.details["child_exit_code"], 7)
        self.assertTrue(self.source.exists())

    def test_xls_completion_is_withheld_if_cleanup_exits_nonzero(self):
        command = self.worker("frame(" + repr(self.item()) + ")\nframe(" + repr(self.item(True)) + ")\nos._exit(9)\n")
        records = []
        with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError):
            with closing(isolation.isolated_source(self.source, kind="xls")) as reader:
                records.extend(reader)
        self.assertEqual([record.tipo for record in records], ["xls"])

    def test_xls_invalid_record_positions_are_protocol_failures(self):
        invalid = self.item()
        invalid["checkpoint"]["row"] = -1
        command = self.worker("frame(" + repr(invalid) + ")\n")
        with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError) as caught:
            self.records()
        self.assertEqual(caught.exception.details["protocol_error"], "invalid_xls_position")

    @unittest.skipUnless(os.name == "posix", "POSIX signal status")
    def test_real_xls_sigsegv_is_contained_in_the_child(self):
        command = self.worker("import resource\nresource.setrlimit(resource.RLIMIT_CORE,(0,0))\n"
                              "os.kill(os.getpid(),signal.SIGSEGV)\n")
        with patch.object(isolation, "_command", return_value=command), self.assertRaises(AcervoReadError) as caught:
            self.records()
        self.assertEqual(caught.exception.details["worker"], "xls")
        self.assertEqual(caught.exception.details["child_exit_code"], -signal.SIGSEGV)


if __name__ == "__main__":
    unittest.main()
