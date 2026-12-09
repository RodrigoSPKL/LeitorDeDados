"""Structured diagnostics retain trusted causes but never source values."""
from contextlib import closing
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.etree.ElementTree import ParseError
import zipfile
import zlib

from leitor_dados.acervo_reader_errors import reader_error_details, sanitize_worker_error, worker_error_details
from leitor_dados.acervo_types import AcervoReadError
from leitor_dados.acervo_readers import read_source
from leitor_dados import xlsx_source
from leitor_dados.consolidate import ConsolidationError
from tests.test_acervo_legacy import _XLS


class AcervoReaderErrorTests(unittest.TestCase):
    def test_allowlist_rejects_untrusted_payloads_without_formatting_them(self):
        cases = [None, "PRIVATE", [], {"exception": []}, {"exception": "PRIVATE"},
                 {"exception": "ValueError", "message": "PRIVATE"},
                 {"exception": "ValueError", "reason": "PRIVATE"},
                 {"exception": "ValueError", "row": True},
                 {"exception": "ValueError", "row": -1},
                 {"exception": "ValueError", "row": 2**63},
                 {"exception": "ValueError", "cause": []},
                 {"exception": "ValueError", "encoding": "PRIVATE"}]
        for value in cases:
            with self.subTest(value=value):
                self.assertIsNone(sanitize_worker_error(value))
        expected = {"exception": "AcervoReadError", "cause": "ValueError", "reason": "xlsx_header_invalid",
                    "sheet": 1, "row": 2}
        self.assertEqual(sanitize_worker_error(expected), expected)

    def test_wrapper_retains_underlying_unicode_coordinates_not_the_damaged_bytes(self):
        try:
            b"FICTITIOUS_PRIVATE_VALUE\x81".decode("cp1252")
        except UnicodeDecodeError as original:
            try:
                raise AcervoReadError("PRIVATE WRAPPER ARGUMENT") from original
            except AcervoReadError as error:
                result = worker_error_details(error)
        self.assertEqual(result["cause"], "UnicodeDecodeError")
        self.assertEqual(result["reason"], "unicode_decode_error")
        self.assertEqual(result["encoding"], "charmap")
        self.assertEqual((result["decode_start"], result["decode_end"]), (24, 25))
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_xml_and_zip_coordinates_classify_failures_without_names_or_messages(self):
        xml = ParseError("PRIVATE XML BODY")
        xml.position = (4, 12)
        self.assertEqual(reader_error_details(xml), {"exception": "ParseError", "reason": "xml_invalid",
                                                     "xml_line": 4, "xml_column": 12})
        crc = reader_error_details(zipfile.BadZipFile("Bad CRC-32 for file 'PRIVATE_FILENAME'"))
        self.assertEqual(crc["zip_reason"], "crc_mismatch")
        self.assertNotIn("PRIVATE", json.dumps(crc))

    def test_exception_context_is_bounded_even_when_the_chain_cycles(self):
        first, second = AcervoReadError("PRIVATE FIRST"), ValueError("PRIVATE SECOND")
        first.__context__ = second
        second.__context__ = first
        result = worker_error_details(first)
        self.assertEqual(result["cause"], "ValueError")
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_real_xlsx_extra_columns_and_repeated_header_keep_technical_locations(self):
        from openpyxl import Workbook
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "fictitious.xlsx"
            for rows, reason, row in (([["code"], ["001", "PRIVATE EXTRA VALUE"]], "row_exceeds_header", 2),
                                      ([["PRIVATE HEADER", "PRIVATE HEADER"], ["001", "002"]], "xlsx_header_invalid", 1)):
                workbook = Workbook()
                workbook.active.title = "PRIVATE SHEET NAME"
                for values in rows:
                    workbook.active.append(values)
                workbook.save(source)
                workbook.close()
                original = source.read_bytes()
                with self.subTest(reason=reason), self.assertRaises(ConsolidationError) as caught:
                    with closing(xlsx_source.iter_records(source)) as reader:
                        list(reader)
                result = worker_error_details(caught.exception)
                self.assertEqual((result["reason"], result["sheet"], result["row"]), (reason, 1, row))
                self.assertNotIn("PRIVATE", json.dumps(result))
                self.assertEqual(source.read_bytes(), original)

    def test_real_xlsx_bad_container_cause_survives_private_library_wrapper(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "private-fixture.xlsx"
            source.write_bytes(b"FICTITIOUS INVALID ZIP")
            with self.assertRaises(ConsolidationError) as caught:
                with closing(xlsx_source.iter_records(source)) as reader:
                    list(reader)
            result = worker_error_details(caught.exception)
            self.assertEqual(result["reason"], "xlsx_unreadable")
            self.assertEqual(result["cause"], "BadZipFile")
            self.assertEqual(result["zip_reason"], "invalid_zip")
            self.assertNotIn("private-fixture", json.dumps(result))

    def test_legacy_warning_is_classified_after_rows_and_still_blocks_completion(self):
        import xlrd
        real_open = xlrd.open_workbook
        warnings = (("*** WARNING: on_demand is not supported for this Excel version.\n",
                     "xls_on_demand_not_supported"),
                    ("PRIVATE WARNING WITH A SOURCE VALUE\n", "xls_diagnostics_present"))
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "fictitious.xls"
            source.write_bytes(zlib.decompress(base64.b64decode(_XLS)))
            original = source.read_bytes()
            for warning, reason in warnings:
                def opener(*args, **options):
                    options["logfile"].write(warning)
                    return real_open(*args, **options)
                rows = []
                with self.subTest(reason=reason), patch.object(xlrd, "open_workbook", side_effect=opener):
                    with self.assertRaises(AcervoReadError) as caught:
                        with closing(read_source(source, kind="xls")) as reader:
                            for record in reader:
                                rows.append(record)
                self.assertEqual(len(rows), 4)
                self.assertTrue(all(record.tipo == "xls" for record in rows))
                result = worker_error_details(caught.exception)
                self.assertEqual(result["reason"], reason)
                self.assertNotIn("PRIVATE", json.dumps(result))
                self.assertEqual(source.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
