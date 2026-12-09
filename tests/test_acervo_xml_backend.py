"""Diagnostic XML A/B preserves fictitious shared strings and security guards."""
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from leitor_dados import acervo_excel_check as check
from leitor_dados import acervo_isolation as isolation
from leitor_dados.acervo_import import APPLICATION_ID, _signature
from leitor_dados.acervo_types import AcervoReadError, SourceRecord


PROJECT = Path(__file__).resolve().parents[1]
MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT = "http://schemas.openxmlformats.org/package/2006/content-types"


class AcervoXmlBackendTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Fictitious archive"
        self.root.mkdir()
        self.source = self.root / "shared-strings.xlsx"

    def workbook(self):
        from openpyxl import Workbook
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Fictitious"
        sheet.append(["code", "note", "total"])
        sheet.append(["0001", "Exemplo caf\u00e9 & <texto>", "=1+2"])
        sheet.append(["0001", "Exemplo caf\u00e9 & <texto>", "=1+2"])
        sheet.append(["0002", "Outro exemplo", 7])
        workbook.save(self.source)
        workbook.close()
        with ZipFile(self.source) as archive:
            files = {entry.filename: archive.read(entry) for entry in archive.infolist()}
        worksheet = ET.fromstring(files["xl/worksheets/sheet1.xml"])
        strings, uses = [], 0
        for cell in worksheet.iter(f"{{{MAIN}}}c"):
            if cell.get("t") == "inlineStr":
                value = "".join(node.text or "" for node in cell.iter(f"{{{MAIN}}}t"))
                if value not in strings:
                    strings.append(value)
                cell.set("t", "s")
                for node in list(cell):
                    cell.remove(node)
                ET.SubElement(cell, f"{{{MAIN}}}v").text = str(strings.index(value))
                uses += 1
            elif cell.find(f"{{{MAIN}}}f") is not None:
                value = cell.find(f"{{{MAIN}}}v")
                value.text = "3"
        table = ET.Element(f"{{{MAIN}}}sst", count=str(uses), uniqueCount=str(len(strings)))
        for value in strings:
            ET.SubElement(ET.SubElement(table, f"{{{MAIN}}}si"), f"{{{MAIN}}}t").text = value
        relationships = ET.fromstring(files["xl/_rels/workbook.xml.rels"])
        ET.SubElement(relationships, f"{{{REL}}}Relationship", Id="rIdFictitiousShared",
                      Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings",
                      Target="sharedStrings.xml")
        content_types = ET.fromstring(files["[Content_Types].xml"])
        ET.SubElement(content_types, f"{{{CONTENT}}}Override", PartName="/xl/sharedStrings.xml",
                      ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml")
        files.update({"xl/worksheets/sheet1.xml": ET.tostring(worksheet),
                      "xl/sharedStrings.xml": ET.tostring(table),
                      "xl/_rels/workbook.xml.rels": ET.tostring(relationships),
                      "[Content_Types].xml": ET.tostring(content_types)})
        self.write_zip(files)
        return files

    def write_zip(self, files):
        with ZipFile(self.source, "w", ZIP_DEFLATED) as archive:
            for name, data in files.items():
                archive.writestr(name, data)

    def records(self, backend):
        with closing(isolation.isolated_source(self.source, xml_backend=backend)) as reader:
            return list(reader)

    def controls(self):
        database = self.root / "archive.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
            connection.execute("CREATE TABLE configuracao(chave TEXT PRIMARY KEY,valor TEXT)")
            connection.executemany("INSERT INTO configuracao VALUES (?,?)",
                                   [("raiz", str(self.root)), ("formato", "1"), ("encoding", "auto")])
            connection.execute("CREATE TABLE fontes(id INTEGER PRIMARY KEY,caminho TEXT,formato TEXT,"
                               "assinatura TEXT,estado TEXT)")
            connection.execute("INSERT INTO fontes VALUES (1,?,'xlsx',?,'importando')",
                               (self.source.name, json.dumps(_signature(self.source))))
            connection.commit()
        return database

    def test_real_shared_strings_full_records_formulas_and_cached_values_match_both_backends(self):
        files = self.workbook()
        self.assertIn("xl/sharedStrings.xml", files)
        self.assertNotIn(b"inlineStr", files["xl/worksheets/sheet1.xml"])
        original = hashlib.sha256(self.source.read_bytes()).hexdigest()
        results = [self.records(backend) for backend in ("default", "python")]
        self.assertEqual(results[0], results[1])
        for rows in results:
            self.assertEqual([record.tipo for record in rows], ["registro"] * 3 + ["controle"])
            self.assertEqual(rows[0].dados, {"code": "0001", "note": "Exemplo caf\u00e9 & <texto>",
                                           "total": {"$excel_formula": "=1+2", "cached": 3}})
            self.assertEqual(rows[0].dados, rows[1].dados)
            self.assertEqual(rows[-1].checkpoint["ordinal"], 3)
        digests = [hashlib.sha256(json.dumps([asdict(record) for record in rows],
                                           sort_keys=True, ensure_ascii=True).encode()).hexdigest()
                   for rows in results]
        self.assertEqual(digests[0], digests[1])
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), original)

    def test_python_backend_is_actual_pure_elementtree_with_mandatory_defusedxml_and_no_lxml(self):
        code = """
import json, sys
from leitor_dados.acervo_worker import _prepare_xml_backend
_prepare_xml_backend('python')
import xml.etree.ElementTree as ET
import defusedxml.ElementTree as protected_tree
from openpyxl.xml import functions
print(json.dumps({'pure_python':ET.Element is ET._Element_Py,
                  'defusedxml':functions.DEFUSEDXML,'lxml':functions.LXML,
                  'accelerator_disabled':sys.modules.get('_elementtree') is None,
                  'accelerator_sentinel_present':'_elementtree' in sys.modules,
                  'treebuilder_python':protected_tree._TreeBuilder is ET.TreeBuilder,
                  'openpyxl_element_python':functions.Element is ET._Element_Py}))
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=PROJECT, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"pure_python": True, "defusedxml": True,
                                                    "lxml": False, "accelerator_disabled": True,
                                                    "accelerator_sentinel_present": True,
                                                    "treebuilder_python": True, "openpyxl_element_python": True})

    def test_preloaded_native_elementtree_is_refused_before_backend_globals_change(self):
        code = """
import os, sys, xml.etree.ElementTree as ET
from leitor_dados.acervo_worker import _prepare_xml_backend
native=sys.modules.get('_elementtree')
before=os.environ.get('OPENPYXL_LXML')
try:
    _prepare_xml_backend('python')
except ValueError:
    assert sys.modules.get('_elementtree') is native
    assert os.environ.get('OPENPYXL_LXML') == before
else:
    raise AssertionError('preloaded native backend must be refused')
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=PROJECT, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_entity_and_external_reference_doctypes_remain_rejected_in_both_backends(self):
        files = self.workbook()
        entity_declarations = [b'<!ENTITY payload "FICTITIOUS ENTITY MUST NOT EXPAND">',
                               b'<!ENTITY payload SYSTEM "file:///FICTITIOUS-UNREADABLE-SECRET">',
                               b'<!ENTITY % external SYSTEM "file:///FICTITIOUS-UNREADABLE-DTD">%external;']
        for declaration in entity_declarations:
            poisoned = dict(files)
            body = files["xl/sharedStrings.xml"].replace(b">code<", b">&payload;<")
            poisoned["xl/sharedStrings.xml"] = b"<!DOCTYPE sst [" + declaration + b"]>" + body
            self.write_zip(poisoned)
            original = self.source.read_bytes()
            for backend in ("default", "python"):
                with self.subTest(backend=backend, declaration=declaration), self.assertRaises(AcervoReadError) as caught:
                    self.records(backend)
                details = check.technical_error(caught.exception)
                self.assertEqual(details["child_exit_code"], 2)
                self.assertIn(details["worker_error"].get("cause"),
                              {"EntitiesForbidden", "ExternalReferenceForbidden", "DTDForbidden"})
                self.assertNotIn("FICTITIOUS ENTITY", json.dumps(details))
                self.assertEqual(self.source.read_bytes(), original)

    def test_invalid_backend_is_refused_before_starting_a_worker_or_opening_a_database(self):
        for backend in ("unsafe", "PYTHON", "", None, True, []):
            with self.subTest(backend=backend), patch.object(isolation.subprocess, "Popen") as popen:
                with self.assertRaises(AcervoReadError):
                    self.records(backend)
                popen.assert_not_called()
            with self.subTest(backend=backend), patch.object(check.sqlite3, "connect") as connect:
                with self.assertRaises(check.AcervoExcelCheckError) as caught:
                    check.check_pending_excel(self.root / "absent.sqlite", xml_backend=backend)
                self.assertEqual(caught.exception.reason, "invalid_xml_backend")
                connect.assert_not_called()

    def test_cli_python_backend_reports_selection_and_keeps_database_and_source_bytes(self):
        self.workbook()
        database = self.controls()
        originals = {path: path.read_bytes() for path in (database, self.source)}
        result = subprocess.run([sys.executable, str(PROJECT / "scripts/verificar_excel_acervo.py"),
                                 "--database", str(database), "--source-id", "1", "--xml-backend", "python"],
                                cwd=self.root.parent, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual((report["scope"], report["xml_backend"], report["checked"]),
                         ("selected_pending_excel", "python", 1))
        self.assertEqual((report["sources"][0]["xml_backend"], report["sources"][0]["rows"]), ("python", 3))
        for path, contents in originals.items():
            self.assertEqual(path.read_bytes(), contents)

    def test_xls_pending_sources_keep_default_parser_when_python_xml_mode_is_selected(self):
        self.source.write_bytes(b"FICTITIOUS XLS MOCK SOURCE")
        database = self.controls()
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("UPDATE fontes SET formato='xls'")
            connection.commit()

        def reader(path, **options):
            self.assertNotIn("xml_backend", options)
            yield SourceRecord("", "controle", None, None, {"kind": "xls", "ordinal": 0, "done": True})

        with patch.object(check, "isolated_source", side_effect=reader):
            report = check.check_pending_excel(database, xml_backend="python")
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual(report["sources"][0]["xml_backend"], "default")

    def test_xml_protection_cannot_be_disabled_by_the_environment_in_python_mode(self):
        self.workbook()
        with patch.dict(os.environ, {"OPENPYXL_DEFUSEDXML": "False"}):
            with self.assertRaises(AcervoReadError) as caught:
                self.records("python")
        details = check.technical_error(caught.exception)
        self.assertEqual(details["child_exit_code"], 2)
        self.assertEqual(details["worker_error"]["reason"], "xml_backend_unavailable")


if __name__ == "__main__":
    unittest.main()
