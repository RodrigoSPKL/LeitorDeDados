"""Real file checks for bounded portal spreadsheet and PDF exports."""
from io import BytesIO
import importlib.util
import json
import unittest
from unittest.mock import patch
import zipfile

from leitor_dados.portal_exports import PortalExportError, export_pdf, export_xlsx


def fixture():
    return [{"documento": "00000000000", "nome": "ANA FICTÍCIA <TESTE> & FILHOS",
             "telefones": [{"ddd": "61", "telefone": "000000000", "whatsapp": "0", "dtatualizacao": "2023-01-02",
                            "classificacao": "=HYPERLINK(\"https://example.invalid\")", "origem": "teste"}],
             "enderecos": [{"cep": "00000000", "uf": "DF", "cidade": "BRASÍLIA", "bairro": "São João",
                            "endereco": "Quadra 1, conjunto A <fictício>", "latitude": "-15,00", "longitude": "-47,00"}],
             "auxilios": [{"valor": "600,00", "municipio": "BRASÍLIA", "uf": "DF", "campo05": "202004",
                           "dados_original": "{\"texto\":\"fictício\"}"}],
             "counts": {"telefones": 1, "enderecos": 1, "auxilios": 1}, "truncated": False}]


@unittest.skipUnless(importlib.util.find_spec("openpyxl"), "openpyxl optional export dependency")
class SpreadsheetExports(unittest.TestCase):
    def workbook(self, people=None, filters=None):
        from openpyxl import load_workbook
        return load_workbook(BytesIO(export_xlsx(fixture() if people is None else people, filters)), read_only=False, data_only=False)

    def test_real_workbook_preserves_identifiers_source_fields_and_literal_formulas(self):
        raw = export_xlsx(fixture(), {"q": "qd 1", "api_key": "must-never-be-exported"})
        from openpyxl import load_workbook
        workbook = load_workbook(BytesIO(raw), data_only=False)
        self.assertEqual(workbook.sheetnames, ["Resumo", "Pessoas", "Telefones", "Enderecos", "Auxilios"])
        self.assertEqual(workbook["Pessoas"]["B6"].value, "00000000000")
        self.assertEqual(workbook["Pessoas"]["B6"].data_type, "s")
        self.assertEqual(workbook["Pessoas"]["D6"].value, 1)
        self.assertEqual(workbook["Telefones"]["E6"].value, "000000000")
        self.assertEqual(workbook["Enderecos"]["D6"].value, "00000000")
        self.assertEqual(workbook["Telefones"]["I6"].value, fixture()[0]["telefones"][0]["classificacao"])
        self.assertEqual(workbook["Telefones"]["I6"].data_type, "s")
        for sheet in workbook:
            self.assertFalse(sheet.sheet_view.showGridLines)
            self.assertEqual(sheet.freeze_panes, "D6")
            self.assertEqual(sheet.row_dimensions[2].height, 23)
            self.assertEqual(sheet.row_dimensions[5].height, 28)
            for row in sheet:
                self.assertFalse(any(cell.data_type == "f" for cell in row))
        self.assertEqual(workbook["Pessoas"].auto_filter.ref, "B5:G6")
        self.assertEqual(workbook["Telefones"].auto_filter.ref, "B5:N6")
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            xml = b"".join(archive.read(name) for name in archive.namelist() if name.endswith(".xml"))
        self.assertNotIn(b"must-never-be-exported", xml)
        self.assertNotIn(b"<f>", xml)
        self.assertIn(b"qd 1", xml)
        workbook.close()

    def test_long_utf16_text_is_split_losslessly_and_controls_remain_visible(self):
        data = fixture()
        original = "A" * 32766 + "\U0001F600" + "ç" * 1000
        data[0]["enderecos"][0]["endereco"] = original
        data[0]["telefones"][0]["classificacao"] = "A\x00B\x01C"
        workbook = self.workbook(data)
        self.assertIn("TextosLongos", workbook.sheetnames)
        self.assertTrue(workbook["Enderecos"]["H6"].value.startswith("[Texto completo em TextosLongos:"))
        reconstructed = "".join(row[5] for row in workbook["TextosLongos"].iter_rows(min_row=6, values_only=True))
        self.assertEqual(reconstructed, original)
        for row in workbook["TextosLongos"].iter_rows(min_row=6, values_only=True):
            self.assertLessEqual(len(row[5].encode("utf-16-le")) // 2, 32767)
        self.assertEqual(workbook["Telefones"]["I6"].value, "A\\u0000B\\u0001C")
        workbook.close()

    def test_zero_people_and_partial_details_are_explained(self):
        workbook = self.workbook([])
        self.assertEqual(workbook["Resumo"]["C7"].value, 0)
        self.assertEqual(workbook["Pessoas"].max_row, 5)
        workbook.close()
        people = fixture()
        people[0]["counts"]["telefones"] = 12
        workbook = self.workbook(people)
        self.assertEqual(workbook["Pessoas"]["D6"].value, 12)
        self.assertEqual(workbook["Pessoas"]["G6"].value, "Sim")
        workbook.close()

    def test_record_limits_reject_instead_of_silently_discarding(self):
        people = fixture()
        with patch("leitor_dados.portal_exports.MAX_XLSX_PEOPLE", 0):
            with self.assertRaises(PortalExportError):
                export_xlsx(people)
        people[0]["telefones"] *= 101
        with self.assertRaises(PortalExportError):
            export_xlsx(people)


@unittest.skipUnless(importlib.util.find_spec("reportlab") and importlib.util.find_spec("pypdf"), "PDF optional export/test dependencies")
class PdfExports(unittest.TestCase):
    def read(self, people=None, filters=None):
        from pypdf import PdfReader
        raw = export_pdf(fixture() if people is None else people, filters)
        self.assertTrue(raw.startswith(b"%PDF-"))
        reader = PdfReader(BytesIO(raw))
        return reader, "\n".join(page.extract_text() for page in reader.pages)

    def test_real_pdf_contains_accents_document_filters_and_safe_source_flags(self):
        reader, text = self.read(filters={"q": "São João", "api_key": "secret-not-exported"})
        self.assertGreaterEqual(len(reader.pages), 1)
        for value in ("ANA FICTÍCIA <TESTE> & FILHOS", "00000000000", "BRASÍLIA", "São João", "600,00",
                      "WhatsApp (flag da fonte): 0", "Página 1", "Consulta de pessoas"):
            self.assertIn(value, text)
        self.assertNotIn("secret-not-exported", text)
        self.assertNotIn("WhatsApp ativo", text)
        self.assertFalse(reader.is_encrypted)

    def test_pdf_paginates_long_data_and_explicitly_reports_limited_facts(self):
        people = fixture() * 24
        people = [dict(person, telefones=person["telefones"] * 15,
                       counts={"telefones": 15, "enderecos": 1, "auxilios": 1}) for person in people]
        people[0] = dict(people[0], nome="LONGO" * 1000)
        reader, text = self.read(people)
        self.assertGreater(len(reader.pages), 2)
        self.assertIn("Exibidos 10 de 15 registros", text)
        self.assertIn("texto resumido", text)
        self.assertIn(f"Página {len(reader.pages)}", text)

    def test_pdf_escapes_control_xml_and_unavailable_unicode_without_crashing(self):
        from leitor_dados import portal_exports
        people = fixture()
        people[0]["nome"] = "<b>literal</b>\x00 Ω 漢 😀"
        portal_exports._pdf_fonts()
        glyphs = dict(portal_exports._FONT_GLYPHS or {point: 1 for point in range(256)})
        glyphs[0x1F600] = 1  # Even a face advertising the emoji must use ASCII.
        with patch.object(portal_exports, "_FONT_GLYPHS", glyphs):
            _, text = self.read(people)
        self.assertIn("<b>literal</b>", text)
        self.assertIn("\\u0000", text)
        # Unavailable font glyphs are represented explicitly, never silently
        # replaced by missing-glyph squares or empty text.
        self.assertTrue("漢" in text or "U+6F22" in text)
        self.assertIn("[U+1F600]", text)
        self.assertNotIn("😀", text)

    def test_pdf_empty_result_and_people_limit(self):
        _, text = self.read([])
        self.assertIn("Nenhuma pessoa encontrada", text)
        with patch("leitor_dados.portal_exports.MAX_PDF_PEOPLE", 0):
            with self.assertRaises(PortalExportError):
                export_pdf(fixture())


if __name__ == "__main__":
    unittest.main()
