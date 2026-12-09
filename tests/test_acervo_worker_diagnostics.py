"""Bounded reader diagnostics never expose fictitious cells, paths or stacks."""
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED

from leitor_dados import acervo_excel_check as check
from leitor_dados import acervo_isolation as isolation
from leitor_dados.acervo_import import APPLICATION_ID, _signature
from leitor_dados.acervo_types import AcervoReadError


PROJECT = Path(__file__).resolve().parents[1]


class AcervoWorkerDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Fictitious archive"
        self.root.mkdir()
        self.source = self.root / "fictitious.xlsx"

    def workbook(self, *, invalid_header=False):
        from openpyxl import Workbook
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "FICTITIOUS PRIVATE SHEET NAME"
        sheet.append([123 if invalid_header else "code", "note"])
        sheet.append(["00001", "FICTITIOUS PRIVATE CELL VALUE"])
        workbook.save(self.source)
        workbook.close()
        return self.source

    def malformed_workbook(self):
        self.workbook()
        with ZipFile(self.source) as archive:
            files = {item.filename: archive.read(item) for item in archive.infolist()}
        files["[Content_Types].xml"] = b"<Types><FICTITIOUS_PRIVATE_BROKEN></Types>"
        with ZipFile(self.source, "w", ZIP_DEFLATED) as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        return self.source

    def worker(self, body):
        script = self.root / "trusted_fixture_worker.py"
        script.write_text("import sys, json, struct\nsys.stdin.buffer.readline()\n"
                          "def frame(value):\n"
                          "    raw=json.dumps(value).encode('utf-8')\n"
                          "    sys.stdout.buffer.write(struct.pack('>I',len(raw))+raw)\n"
                          "    sys.stdout.buffer.flush()\n" + body, encoding="utf-8")
        return [sys.executable, "-u", str(script)]

    def failure(self, *, command=None):
        obtained = []
        context = patch.object(isolation, "_command", return_value=command) if command else closing(io.BytesIO())
        with context, self.assertRaises(AcervoReadError) as caught:
            with closing(isolation.isolated_source(self.source)) as reader:
                obtained.extend(reader)
        return caught.exception, obtained

    def controls(self, sources):
        database = self.root / "archive.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
            connection.execute("CREATE TABLE configuracao(chave TEXT PRIMARY KEY,valor TEXT)")
            connection.executemany("INSERT INTO configuracao VALUES (?,?)",
                                   [("raiz", str(self.root)), ("formato", "1"), ("encoding", "auto")])
            connection.execute("CREATE TABLE fontes(id INTEGER PRIMARY KEY,caminho TEXT,formato TEXT,"
                               "assinatura TEXT,estado TEXT)")
            for source_id, source, state in sources:
                connection.execute("INSERT INTO fontes VALUES (?,?,?,?,?)",
                                   (source_id, source.name, "xlsx", json.dumps(_signature(source)), state))
            connection.commit()
        return database

    def test_real_xlsx_invalid_xml_is_reported_as_bounded_structured_details(self):
        self.malformed_workbook()
        original = self.source.read_bytes()
        error, rows = self.failure()
        details = check.technical_error(error)
        self.assertEqual(rows, [])
        self.assertEqual(details["child_exit_code"], 2)
        self.assertIsInstance(details.get("worker_error"), dict, error.details)
        self.assertIn("exception", details["worker_error"])
        self.assertEqual(details["worker_error"]["reason"], "xlsx_unreadable")
        self.assertIn(details["worker_error"]["cause"], {"ParseError", "XMLSyntaxError", "ExpatError"})
        compact = json.dumps(details)
        for private in (str(self.source), self.source.name, "FICTITIOUS PRIVATE", "diagnostic"):
            self.assertNotIn(private, compact)
        self.assertEqual(self.source.read_bytes(), original)

    def test_real_worker_missing_excel_dependency_has_a_structured_cause(self):
        self.workbook()
        command = [sys.executable, "-S", "-X", "faulthandler", "-u",
                   str(PROJECT / "leitor_dados/acervo_worker.py")]
        error, _ = self.failure(command=command)
        details = check.technical_error(error)
        self.assertEqual(details["child_exit_code"], 2)
        self.assertIsInstance(details.get("worker_error"), dict, error.details)
        worker_error = details["worker_error"]
        self.assertTrue(worker_error.get("cause") in {"ImportError", "ModuleNotFoundError"}
                        or "depend" in worker_error.get("reason", ""), worker_error)
        self.assertNotIn("diagnostic", details)
        self.assertNotIn(str(self.source), json.dumps(details))

    def test_final_structured_line_is_accepted_after_private_traceback_and_stays_bounded(self):
        value = {"worker_error": {"exception": "ValueError"}}
        stream = io.BytesIO(b"FICTITIOUS PRIVATE TRACEBACK\n" * 500 + json.dumps(value).encode() + b"\n")
        self.assertEqual(isolation._structured_worker_error(stream), value["worker_error"])

    def test_malformed_forged_duplicate_long_or_multiline_structured_stderr_is_ignored(self):
        valid = b'{"worker_error":{"exception":"ValueError"}}'
        cases = [
            b'{"worker_error":{"exception":"ValueError","message":"PRIVATE"}}',
            b'{"worker_error":{"exception":"ValueError","exception":"OSError"}}',
            b'{"worker_error":{"exception":"ValueError"},"worker_error":{"exception":"OSError"}}',
            b'{"worker_error":{"exception":"/PRIVATE/PATH"}}',
            b'{"worker_error":{"exception":["ValueError"]}}',
            b'{"worker_error":{"exception":"ValueError","row":true}}',
            b'{"worker_error":{"exception":"ValueError","row":999999999999999999999999}}',
            b'{"worker_error":{"exception":"ValueError","cause":{"path":"PRIVATE"}}}',
            b' ' * isolation.MAX_ERROR_LINE_BYTES + valid,
            b'{\n"worker_error":{"exception":"ValueError"}\n}',
            valid + b'\nPRIVATE NONJSON LAST LINE\n',
            b'{"worker_error":{"exception":"ValueError"}}\xff',
            b'{"worker_error":"ValueError"}',
        ]
        for value in cases:
            with self.subTest(value=value[:100]):
                self.assertIsNone(isolation._structured_worker_error(io.BytesIO(value)))

    def test_structured_error_after_completion_is_not_success_even_if_child_exits_zero(self):
        self.source.write_bytes(b"FICTITIOUS WORKER INPUT")
        record = {"tabela": "Example", "tipo": "registro", "dados": {"code": "0001"},
                  "conteudo": None, "checkpoint": {"kind": "xlsx", "ordinal": 1, "done": False}}
        completion = {**record, "tabela": "", "tipo": "controle", "dados": None,
                      "checkpoint": {"kind": "xlsx", "ordinal": 1, "done": True}}
        command = self.worker("frame(" + repr(record) + ")\nframe(" + repr(completion) + ")\n"
                              "print(json.dumps({'worker_error':{'exception':'ValueError'}}),file=sys.stderr,flush=True)\n")
        error, obtained = self.failure(command=command)
        self.assertEqual([item.tipo for item in obtained], ["registro"])
        self.assertEqual(error.details["child_exit_code"], 0)
        self.assertEqual(check.technical_error(error)["worker_error"], {"exception": "ValueError"})

    def test_compact_diagnostic_rejects_forged_worker_error_in_an_exception(self):
        cases = [{"exception": "ValueError", "message": "PRIVATE CELL"},
                 {"exception": ["ValueError"]}]
        for worker_error in cases:
            error = AcervoReadError("PRIVATE SOURCE MESSAGE")
            error.details = {"diagnostic": "PRIVATE STACK", "worker_error": worker_error}
            compact = check.technical_error(error)
            self.assertNotIn("worker_error", compact)
            self.assertNotIn("PRIVATE", json.dumps(compact))

    def test_explicit_selection_reads_only_requested_pending_ids_and_declares_its_scope(self):
        source = self.workbook()
        other = self.root / "other.xlsx"
        other.write_bytes(b"UNSELECTED SOURCE MUST NEVER REACH A READER")
        database = self.controls([(1, source, "importando"), (2, other, "importando")])
        original_database = database.read_bytes()
        report = check.check_pending_excel(database, source_ids=[1, 1])
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual(report["scope"], "selected_pending_excel")
        self.assertEqual([item["source_id"] for item in report["sources"]], [1])
        self.assertEqual(report["checked"], 1)
        self.assertEqual(database.read_bytes(), original_database)
        self.assertEqual(other.read_bytes(), b"UNSELECTED SOURCE MUST NEVER REACH A READER")

    def test_invalid_or_nonpending_requested_ids_are_rejected_before_any_worker(self):
        source = self.workbook()
        database = self.controls([(1, source, "importando"), (2, source, "carregado")])
        for ids in ([], [0], [-1], [True], ["1"], [2**63], list(range(1, 102))):
            with self.subTest(ids=ids), patch.object(check, "isolated_source") as worker:
                with self.assertRaises(check.AcervoExcelCheckError) as caught:
                    check.check_pending_excel(database, source_ids=ids)
                self.assertEqual(caught.exception.reason, "invalid_source_selection")
                worker.assert_not_called()
        for ids in ([2], [999], [1, 2]):
            with self.subTest(ids=ids), patch.object(check, "isolated_source") as worker:
                with self.assertRaises(check.AcervoExcelCheckError) as caught:
                    check.check_pending_excel(database, source_ids=ids)
                self.assertEqual(caught.exception.reason, "source_not_pending")
                worker.assert_not_called()

    def test_real_cli_source_id_omits_an_unselected_failure(self):
        source = self.workbook()
        other = self.root / "unselected.xlsx"
        other.write_bytes(b"INVALID UNSELECTED WORKBOOK")
        database = self.controls([(1, source, "importando"), (2, other, "importando")])
        result = subprocess.run([sys.executable, str(PROJECT / "scripts/verificar_excel_acervo.py"),
                                 "--database", str(database), "--source-id", "1"], cwd=self.root.parent,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual((report["scope"], report["checked"], report["passed"]),
                         ("selected_pending_excel", 1, 1))
        self.assertEqual(report["sources"][0]["source_id"], 1)
        self.assertNotIn("unselected.xlsx", result.stdout + result.stderr)

    def test_real_cli_prints_the_structured_xml_error_without_private_values(self):
        source = self.malformed_workbook()
        database = self.controls([(1, source, "importando")])
        original_database = database.read_bytes()
        original_source = source.read_bytes()
        result = subprocess.run([sys.executable, str(PROJECT / "scripts/verificar_excel_acervo.py"),
                                 "--database", str(database), "--source-id", "1"], cwd=self.root.parent,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        checked = next(event for event in events if event["stage"] == "excel_source_checked")
        self.assertEqual(checked["worker_error"]["reason"], "xlsx_unreadable")
        self.assertIn(checked["worker_error"]["cause"], {"ParseError", "XMLSyntaxError", "ExpatError"})
        self.assertEqual(checked["child_exit_code"], 2)
        self.assertNotIn("FICTITIOUS PRIVATE", result.stdout + result.stderr)
        self.assertNotIn(str(self.source), result.stdout + result.stderr)
        self.assertEqual(database.read_bytes(), original_database)
        self.assertEqual(source.read_bytes(), original_source)


if __name__ == "__main__":
    unittest.main()
