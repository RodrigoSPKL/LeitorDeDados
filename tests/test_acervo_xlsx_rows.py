"""Fictitious XLSX files preserve irregular rows in the append-only importer."""
from contextlib import closing
from datetime import datetime, time, timedelta
import hashlib
from pathlib import Path
import re
import tempfile
import unittest
from zipfile import ZipFile, ZIP_DEFLATED

from openpyxl import Workbook
from openpyxl.worksheet.formula import ArrayFormula

from leitor_dados import acervo_xlsx, xlsx_source
from leitor_dados.acervo_readers import read_source
from leitor_dados.acervo_types import AcervoReadError
from leitor_dados.consolidate import ConsolidationError


class AcervoXlsxRowsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "fictitious.xlsx"

    def workbook(self, rows, *, extra=None):
        workbook = Workbook()
        workbook.active.title = "Example"
        for row in rows:
            workbook.active.append(row)
        if extra is not None:
            extra(workbook)
        workbook.save(self.source)
        workbook.close()

    def patch_zip(self, name, change):
        replacement = self.root / "patched.zip"
        with ZipFile(self.source) as source, ZipFile(replacement, "w", ZIP_DEFLATED) as target:
            for info in source.infolist():
                value = source.read(info.filename)
                target.writestr(info, change(value) if info.filename == name else value)
        replacement.replace(self.source)

    def records(self):
        before = hashlib.sha256(self.source.read_bytes()).digest()
        with closing(acervo_xlsx.iter_records(self.source)) as rows:
            actual = list(rows)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), before)
        return actual

    def test_duplicate_blank_and_numeric_first_rows_are_preserved_as_positional_data(self):
        for header, values in ((["code", "code"], ["code", "code"]),
                               (["code", None, "name"], ["code", None, "name"]),
                               (["code", "", "name"], ["code", None, "name"]),
                               ([7, "name"], [7, "name"])):
            with self.subTest(header=header):
                self.workbook([header, ["0001", "same"], ["0001", "same"]])
                records = self.records()
                self.assertEqual(len(records), 3)
                self.assertEqual(records[0][1], {"$xlsx_posicional": True, "$linha_excel": 1, "$valores": values})
                self.assertEqual(records[1][1]["$valores"], ["0001", "same"])
                self.assertEqual(records[2][1]["$valores"], ["0001", "same"])
                self.assertEqual(records[2][1]["$linha_excel"], 3)

    def test_valid_named_rows_match_the_existing_strict_reader(self):
        self.workbook([[None], ["code", "name", None], ["0001", "first"], [], ["0002"], ["0002"]])
        with closing(xlsx_source.iter_records(self.source)) as source:
            expected = list(source)
        self.assertEqual(self.records(), expected)
        self.assertEqual(expected[-1], ("Example", {"code": "0002", "name": None}))
        self.workbook([[" ", " label "], ["kept", "exact"]])
        with closing(xlsx_source.iter_records(self.source)) as source:
            expected = list(source)
        self.assertEqual(self.records(), expected)
        self.assertEqual(expected[0][1], {" ": "kept", " label ": "exact"})

    def test_old_strict_reader_still_rejects_irregular_headers(self):
        self.workbook([["duplicate", "duplicate"], ["first", "second"]])
        with closing(xlsx_source.iter_records(self.source)) as source:
            with self.assertRaises(ConsolidationError):
                list(source)
        self.assertEqual(len(self.records()), 2)

    def test_first_nonempty_row_keeps_physical_row_number_and_empty_rows_are_skipped(self):
        self.workbook([[], [None], [1, "name"], [], [0, False]])
        records = self.records()
        self.assertEqual([record[1]["$linha_excel"] for record in records], [3, 5])
        self.assertEqual(records[1][1]["$valores"], [0, False])

    def test_one_irregular_first_row_is_one_record_and_valid_header_only_is_empty(self):
        self.workbook([[1, 2, 3]])
        self.assertEqual(self.records(), [("Example", {"$xlsx_posicional": True, "$linha_excel": 1, "$valores": [1, 2, 3]})])
        self.workbook([["code", "name"]])
        self.assertEqual(self.records(), [])

    def test_hidden_sheets_and_normal_sheets_keep_independent_header_modes(self):
        def extra(workbook):
            hidden = workbook.create_sheet("Hidden")
            hidden.sheet_state = "hidden"
            hidden.append(["duplicate", "duplicate"])
            hidden.append(["0003", "third"])
            workbook.create_sheet("Empty")

        self.workbook([["code", "name"], ["0001", "first"], ["0002", "second"]], extra=extra)
        records = self.records()
        self.assertEqual([record[0] for record in records], ["Example", "Example", "Hidden", "Hidden"])
        self.assertEqual(records[0][1], {"code": "0001", "name": "first"})
        self.assertTrue(records[2][1]["$xlsx_posicional"])
        self.assertEqual(records[3][1]["$valores"], ["0003", "third"])

    def test_later_wider_row_is_positional_and_named_rows_before_and_after_are_unchanged(self):
        self.workbook([["code", "name"], ["0001", "first"], ["0002", None, "extra"], ["0003", "last"]])
        records = self.records()
        self.assertEqual(records[0][1], {"code": "0001", "name": "first"})
        self.assertEqual(records[1][1], {"$xlsx_posicional": True, "$linha_excel": 3,
                                         "$valores": ["0002", None, "extra"]})
        self.assertEqual(records[2][1], {"code": "0003", "name": "last"})

    def test_positional_cells_keep_dates_numbers_boolean_errors_and_formula_cache(self):
        self.workbook([
            ["duplicate", "duplicate"],
            ["0001", 7, 2.5, True, None, datetime(2026, 1, 2, 12, 30),
             time(13, 14), timedelta(hours=27), "#DIV/0!", "=1+2"],
        ])
        self.patch_zip("xl/worksheets/sheet1.xml", lambda value: re.sub(
            rb'(<f>1\+2</f>)<v(?:\s*/>|></v>)', rb'\1<v>3</v>', value))
        values = self.records()[1][1]["$valores"]
        self.assertEqual(values[:5], ["0001", 7, 2.5, True, None])
        self.assertEqual(values[5], {"$excel_datetime": "2026-01-02T12:30:00"})
        self.assertEqual(values[6], {"$excel_time": "13:14:00"})
        self.assertEqual(values[7], {"$excel_duration_seconds": 97200.0})
        self.assertEqual(values[8], {"$excel_error": "#DIV/0!"})
        self.assertEqual(values[9], {"$excel_formula": "=1+2", "cached": 3})

    def test_first_row_with_a_formula_is_data_including_its_cached_value(self):
        self.workbook([["=1+2", "name"], ["0001", "first"]])
        self.patch_zip("xl/worksheets/sheet1.xml", lambda value: re.sub(
            rb'(<f>1\+2</f>)<v(?:\s*/>|></v>)', rb'\1<v>3</v>', value))
        records = self.records()
        self.assertEqual(records[0][1]["$valores"][0], {"$excel_formula": "=1+2", "cached": 3})
        self.assertEqual(records[1][1]["$valores"], ["0001", "first"])

    def test_valid_header_above_the_old_256_column_limit_keeps_all_fields(self):
        columns = [f"column_{number}" for number in range(300)]
        values = [f"value_{number}" for number in range(300)]
        self.workbook([columns, values])
        self.assertEqual(self.records(), [("Example", dict(zip(columns, values)))])

    def test_rows_beyond_the_excel_column_limit_are_refused_without_truncation(self):
        self.workbook([["duplicate"] * 16385])
        original = self.source.read_bytes()
        with closing(acervo_xlsx.iter_records(self.source)) as source:
            with self.assertRaises(AcervoReadError) as caught:
                list(source)
        self.assertEqual(caught.exception.details["reason"], "invalid_value")
        self.assertEqual(caught.exception.details["sheet"], 1)
        self.assertEqual(caught.exception.details["row"], 1)
        self.assertEqual(self.source.read_bytes(), original)

    def test_wrong_dimension_does_not_hide_extra_cells_or_rows(self):
        self.workbook([["code", "name"], ["0001", "first"], ["0002", "second", "extra"]])
        self.patch_zip("xl/worksheets/sheet1.xml", lambda value: re.sub(
            rb'<dimension ref="[^"]+"', b'<dimension ref="A1:A1"', value))
        records = self.records()
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1][1]["$valores"], ["0002", "second", "extra"])

    def test_resume_after_named_first_sheet_keeps_the_first_record_of_irregular_second_sheet(self):
        def extra(workbook):
            sheet = workbook.create_sheet("Second")
            sheet.append([1, "label"])
            sheet.append(["0003", "third"])

        self.workbook([["code", "name"], ["0001", "first"], ["0002", "second"]], extra=extra)
        with closing(read_source(self.source, kind="xlsx")) as source:
            first = next(source)
            second = next(source)
        self.assertEqual(second.checkpoint["ordinal"], 2)
        self.assertEqual(first.dados, {"code": "0001", "name": "first"})
        with closing(read_source(self.source, kind="xlsx", checkpoint=second.checkpoint)) as source:
            remaining = list(source)
        self.assertEqual(remaining[0].tabela, "Second")
        self.assertEqual(remaining[0].dados["$valores"], [1, "label"])
        self.assertEqual(remaining[1].dados["$valores"], ["0003", "third"])
        self.assertEqual(remaining[-1].tipo, "controle")
        self.assertEqual(remaining[-1].checkpoint["ordinal"], 4)

    def test_resume_before_wider_row_keeps_named_prefix_and_does_not_duplicate_it(self):
        self.workbook([["code"], ["0001"], ["0002", "extra"], ["0002", "extra"]])
        with closing(read_source(self.source, kind="xlsx")) as source:
            first = next(source)
        with closing(read_source(self.source, kind="xlsx", checkpoint=first.checkpoint)) as source:
            records = list(source)
        self.assertEqual(first.dados, {"code": "0001"})
        self.assertEqual([record.dados["$valores"] for record in records[:-1]],
                         [["0002", "extra"], ["0002", "extra"]])
        self.assertEqual(records[-1].checkpoint["ordinal"], 3)

    def test_special_formula_still_fails_with_bounded_coordinates(self):
        self.workbook([["duplicate", "duplicate"], ["0001", ArrayFormula(ref="B2", text="=SUM(A1:A2)")]])
        with closing(acervo_xlsx.iter_records(self.source)) as source:
            with self.assertRaises(AcervoReadError) as caught:
                list(source)
        self.assertEqual(caught.exception.details["reason"], "special_formula_unsupported")
        self.assertEqual(caught.exception.details["row"], 2)
        self.assertEqual(caught.exception.details["column"], 2)

    def test_corrupt_xml_diagnostics_do_not_contain_cell_contents(self):
        self.workbook([["code"], ["PRIVATE_FIXTURE_CELL"]])
        self.patch_zip("xl/worksheets/sheet1.xml", lambda value: b"invalid XML PRIVATE_FIXTURE_CELL")
        with closing(acervo_xlsx.iter_records(self.source)) as source:
            with self.assertRaises(AcervoReadError) as caught:
                list(source)
        self.assertNotIn("PRIVATE_FIXTURE_CELL", str(caught.exception))
        self.assertNotIn("PRIVATE_FIXTURE_CELL", repr(caught.exception.details))


if __name__ == "__main__":
    unittest.main()
